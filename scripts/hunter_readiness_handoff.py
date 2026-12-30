"""Trusted scoped handoff of affected PR identities from a default-branch producer
workflow (Governance Reconcile / Issue Agent Knowledge) to merge readiness.

A ``workflow_run`` completion from these producers is only a wake-up. Their own
run is a default-branch run without a ``pull_requests`` association, so the
affected PR identities must be carried explicitly. This module turns that event
into an identity-only PR set, and fails closed unless the completed run is one of
the trusted producer workflows, ran on the default branch, succeeded, and
published a uniquely named, digest-bound Actions artifact whose signed evidence
names exactly those PR identities.

It mirrors the canonical resolution reconcile ingress
(``scripts/hunter_resolution_reconcile_ingress.py``): a digest authenticates the
artifact bytes, and the source workflow path, default-branch lineage and run
identity authenticate the execution that produced them. No caller-authored
payload, ref selection, workflow dispatch, or readiness authority is accepted.
Any missing, stale, forged or ambiguous evidence yields an empty set, leaving the
bounded scheduled sweep as the only recovery.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import re
import zipfile
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from hunter_resolution_reconcile_ingress import _evidence_document, _parse_pr_numbers, _positive_int

REVIEW_RELATIVE_PATH = ".hunter/pre-ready-hostile-review.json"
HANDOFF_SCHEMA = "hunter-readiness-handoff-v1"
HANDOFF_FILE = "readiness-handoff.json"

#: Producer workflows whose default-branch completion carries affected PR
#: identities that merge readiness must refresh without a global sweep.
PRODUCER_WORKFLOWS = {
    "Hunter Governance Review Reconcile": ".github/workflows/hunter-governance-reconcile.yml",
    "Hunter / Issue Agent Knowledge": ".github/workflows/hunter-issue-agent-knowledge.yml",
}

MAX_PULL_REQUEST_NUMBER = 1_000_000
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^sha256:([0-9a-f]{64})$")


def handoff_artifact_name(run_id: int, attempt: int) -> str:
    return f"hunter-readiness-handoff-{run_id}-{attempt}"


def handoff_source(
    event: Mapping[str, Any], *, repository: str, event_name: str | None = None
) -> tuple[int, int, int, str, str, str] | None:
    """Verify event-only prerequisites before any artifact API reads."""
    name = event_name if event_name is not None else event.get("name")
    if name != "workflow_run":
        return None
    run = event.get("workflow_run")
    event_repository = event.get("repository")
    if not isinstance(run, Mapping) or not isinstance(event_repository, Mapping):
        return None
    if event_repository.get("full_name") != repository or not _positive_int(event_repository.get("id")):
        return None
    default_branch = event_repository.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        return None

    workflow_name = run.get("name")
    expected_path = PRODUCER_WORKFLOWS.get(str(workflow_name))
    if expected_path is None or run.get("path") != expected_path:
        return None
    if run.get("head_branch") != default_branch:
        return None
    if run.get("conclusion") != "success" or run.get("status") != "completed":
        return None
    if not _positive_int(run.get("id")) or not _positive_int(run.get("run_attempt")):
        return None
    head = run.get("head_sha")
    if not isinstance(head, str) or _SHA40.fullmatch(head) is None:
        return None

    return (
        int(run["id"]),
        int(run["run_attempt"]),
        int(event_repository["id"]),
        default_branch,
        head,
        str(workflow_name),
    )


def select_handoff_pull_requests(
    event: Mapping[str, Any],
    artifacts: Mapping[str, Any],
    archive: bytes,
    *,
    repository: str,
    event_name: str | None = None,
) -> tuple[int, ...]:
    """Return only the PR identities authenticated by a trusted producer handoff.

    Every identity is bound to one authenticated default-branch producer run, one
    unexpired artifact with a verified digest, and one signed evidence document
    naming that exact run. Any ambiguity is an empty result: the scheduled sweep
    remains recovery, and no failed, stale, forged or caller-shaped event can
    create a false readiness refresh.
    """
    source = handoff_source(event, repository=repository, event_name=event_name)
    if source is None:
        return ()
    run_id, attempt, repository_id, default_branch, head, workflow_name = source

    expected_name = handoff_artifact_name(run_id, attempt)
    listed = artifacts.get("artifacts")
    if not isinstance(listed, Sequence) or isinstance(listed, (str, bytes)):
        return ()
    matches = [item for item in listed if isinstance(item, Mapping) and item.get("name") == expected_name]
    if len(matches) != 1:
        return ()
    artifact = matches[0]
    artifact_run = artifact.get("workflow_run")
    if not isinstance(artifact_run, Mapping) or bool(artifact.get("expired")) or not _positive_int(artifact.get("id")):
        return ()
    digest = artifact.get("digest")
    if not isinstance(digest, str) or (match := _DIGEST.fullmatch(digest)) is None:
        return ()
    if not hmac.compare_digest(match.group(1), hashlib.sha256(archive).hexdigest()):
        return ()
    if (
        artifact_run.get("id") != run_id
        or artifact_run.get("repository_id") != repository_id
        or artifact_run.get("head_repository_id") != repository_id
        or artifact_run.get("head_branch") != default_branch
        or artifact_run.get("head_sha") != head
    ):
        return ()

    parsed = _handoff_document(archive)
    if parsed is None:
        return ()
    if (
        parsed.get("schema") != HANDOFF_SCHEMA
        or parsed.get("repository") != repository
        or parsed.get("workflow") != workflow_name
        or parsed.get("run_id") != run_id
        or parsed.get("run_attempt") != attempt
        or parsed.get("head_sha") != head
    ):
        return ()
    return _parse_pr_numbers(parsed.get("pr_numbers"))


def _handoff_document(archive: bytes) -> dict[str, Any] | None:
    return _evidence_document(archive, expected_file=HANDOFF_FILE)


OWNER_SCHEMA = "hunter-owner-readiness-v1"
OWNER_FILE = "owner-readiness.json"
OWNER_CONTEXT = "Hunter Merge Readiness"
OWNER_WORKFLOW_PATH = ".github/workflows/hunter-merge-readiness.yml"
OWNER_JOB = "Hunter Merge Readiness Controller"
OWNER_PUBLISH_STEP = "Publish current-state merge readiness"
OWNER_UPLOAD_STEP = "Preserve exact-head Readiness publication receipt"
OWNER_PARTIAL_STEP = "Report partial Readiness failures"
OWNER_RENEWAL_SECONDS = 6 * 24 * 60 * 60  # renew on natural work before the seven-day artifact expiry
OWNER_EVENTS = frozenset({"workflow_dispatch", "workflow_run", "schedule", "pull_request_target"})
OWNER_ARCHIVE_LIMIT = 128 * 1024


def owner_receipt_name(run_id: int, attempt: int) -> str:
    return f"hunter-owner-readiness-{run_id}-{attempt}"


def owner_status_run_url(repository: str, run_id: int, attempt: int) -> str:
    return f"https://github.com/{repository}/actions/runs/{run_id}/attempts/{attempt}"


def owner_status_origin(status: Mapping[str, Any], repository: str) -> tuple[int, int] | None:
    match = re.fullmatch(
        rf"https://github\.com/{re.escape(repository)}/actions/runs/([1-9][0-9]*)/attempts/([1-9][0-9]*)",
        str(status.get("target_url") or ""),
    )
    return (int(match[1]), int(match[2])) if match is not None else None


def owner_receipt_is_missing(status: Mapping[str, Any], repository: str, get: Callable[[str], Any]) -> bool:
    """Only proven absence after the exact producing attempt ends permits automatic repair."""
    origin = owner_status_origin(status, repository)
    if origin is None:
        return False
    run, attempt = origin

    def definitely_missing() -> bool:
        artifacts = get(f"actions/runs/{run}/artifacts?per_page=100")
        if not isinstance(artifacts, Mapping):
            return False
        rows = artifacts.get("artifacts")
        count = artifacts.get("total_count")
        if (
            not isinstance(rows, list)
            or type(count) is not int
            or count != len(rows)
            or count > 100
            or not all(isinstance(row, Mapping) for row in rows)
        ):
            return False
        matches = [row for row in rows if row.get("name") == owner_receipt_name(run, attempt)]
        return not matches or (len(matches) == 1 and matches[0].get("expired") is True)

    if not definitely_missing():
        return False
    snapshot = get(f"actions/runs/{run}/attempts/{attempt}")
    if not (
        isinstance(snapshot, Mapping)
        and snapshot.get("id") == run
        and snapshot.get("run_attempt") == attempt
        and snapshot.get("path") == OWNER_WORKFLOW_PATH
        and snapshot.get("head_branch") == "main"
        and snapshot.get("status") == "completed"
    ):
        return False
    # The first listing may have raced the upload before the attempt completed.
    # Recheck once, only on the potentially orphaned status, after terminal proof.
    return definitely_missing()


def verify_owner_status_receipt(
    status: Mapping[str, Any],
    app_id: int,
    *,
    repository: str,
    pr_number: int,
    head_sha: str,
    controller_sha: str,
    get: Callable[[str], Any],
    get_bytes: Callable[[str], bytes],
) -> bool:
    """Authenticate the latest status via the official Actions workflow, job and receipt."""
    if (
        not isinstance(head_sha, str)
        or _SHA40.fullmatch(head_sha) is None
        or not isinstance(controller_sha, str)
        or _SHA40.fullmatch(controller_sha) is None
        or controller_sha == head_sha
        or not _positive_int(pr_number)
        or not _positive_int(app_id)
        or not _positive_int(status.get("id"))
        or status.get("context") != OWNER_CONTEXT
        or status.get("state") != "pending"
        # This is the status resource, not creator.id and not the run URL.
        # GitHub's protected merge enforces the status integration pin itself.
        or status.get("url") != f"https://api.github.com/repos/{repository}/statuses/{head_sha}"
    ):
        return False
    origin = owner_status_origin(status, repository)
    if origin is None:
        return False
    run_id, attempt = origin
    run = get(f"actions/runs/{run_id}/attempts/{attempt}")
    if not isinstance(run, Mapping):
        return False
    repo = run.get("repository")
    head_repo = run.get("head_repository")
    if (
        not isinstance(repo, Mapping)
        or not isinstance(head_repo, Mapping)
        or repo.get("full_name") != repository
        or not _positive_int(repo.get("id"))
        or head_repo.get("id") != repo.get("id")
        or head_repo.get("full_name") != repository
        or run.get("id") != run_id
        or run.get("run_attempt") != attempt
        or run.get("path") != OWNER_WORKFLOW_PATH
        or run.get("event") not in OWNER_EVENTS
        or run.get("head_branch") != "main"
        or run.get("head_sha") != controller_sha
        or run.get("status") != "completed"
        or run.get("conclusion") not in {"success", "failure"}
    ):
        return False

    jobs = get(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    job = _one_owner_entry(jobs, "jobs", OWNER_JOB)
    if (
        job is None
        or job.get("run_id") != run_id
        or job.get("run_attempt") != attempt
        or job.get("head_sha") != controller_sha
        or job.get("status") != "completed"
        or job.get("conclusion") != run.get("conclusion")
        or not _owner_receipt_steps(job, partial=run.get("conclusion") == "failure")
    ):
        return False
    check_url = re.fullmatch(
        rf"https://api\.github\.com/repos/{re.escape(repository)}/check-runs/([1-9][0-9]*)",
        str(job.get("check_run_url") or ""),
    )
    if check_url is None:
        return False
    check = get(f"check-runs/{check_url[1]}")
    if not isinstance(check, Mapping) or not isinstance(check.get("app"), Mapping):
        return False
    if (
        check.get("id") != int(check_url[1])
        or check["app"].get("id") != app_id
        or check.get("name") != OWNER_JOB
        or check.get("head_sha") != controller_sha
        or check.get("status") != "completed"
        or check.get("conclusion") != job.get("conclusion")
    ):
        return False
    artifacts = get(f"actions/runs/{run_id}/artifacts?per_page=100")
    artifact = _one_owner_entry(artifacts, "artifacts", owner_receipt_name(run_id, attempt))
    origin = artifact.get("workflow_run") if artifact else None
    if artifact is None or not isinstance(origin, Mapping):
        return False
    digest = _DIGEST.fullmatch(str(artifact.get("digest") or ""))
    size = artifact.get("size_in_bytes")
    if (
        not _positive_int(artifact.get("id"))
        or artifact.get("expired") is not False
        or not _positive_int(size)
        or size > OWNER_ARCHIVE_LIMIT
        or digest is None
        or origin.get("id") != run_id
        or origin.get("repository_id") != repo["id"]
        or origin.get("head_repository_id") != repo["id"]
        or origin.get("head_branch") != "main"
        or origin.get("head_sha") != controller_sha
    ):
        return False
    data = get_bytes(f"actions/artifacts/{artifact['id']}/zip")
    if (
        not isinstance(data, bytes)
        or len(data) != size
        or not hmac.compare_digest(digest[1], hashlib.sha256(data).hexdigest())
    ):
        return False
    doc = _evidence_document(data, expected_file=OWNER_FILE, max_file_size=OWNER_ARCHIVE_LIMIT)
    if (
        doc is None
        or doc.get("schema") != OWNER_SCHEMA
        or doc.get("repository") != repository
        or doc.get("run_id") != run_id
        or doc.get("run_attempt") != attempt
        or doc.get("controller_sha") != controller_sha
        or not isinstance(doc.get("receipts"), list)
        or not 1 <= len(doc["receipts"]) <= 100
        or not all(isinstance(item, dict) for item in doc["receipts"])
    ):
        return False
    rows = [item for item in doc["receipts"] if item.get("pr") == pr_number]
    return rows == [
        {"pr": pr_number, "head_sha": head_sha, "status_id": status["id"], "description": status.get("description")}
    ]


def _owner_receipt_steps(job: Mapping[str, Any], *, partial: bool) -> bool:
    steps = job.get("steps")
    if not isinstance(steps, list):
        return False
    expected = {
        OWNER_PUBLISH_STEP: "success",
        OWNER_UPLOAD_STEP: "success",
        OWNER_PARTIAL_STEP: "failure" if partial else "skipped",
    }
    for name, conclusion in expected.items():
        matches = [step for step in steps if isinstance(step, Mapping) and step.get("name") == name]
        if len(matches) != 1 or matches[0].get("status") != "completed" or matches[0].get("conclusion") != conclusion:
            return False
    return True


def _one_owner_entry(payload: object, key: str, name: str) -> Mapping[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    entries = payload.get(key)
    count = payload.get("total_count")
    if (
        not isinstance(entries, list)
        or type(count) is not int
        or count != len(entries)
        or count > 100
        or not all(isinstance(item, Mapping) for item in entries)
    ):
        return None
    relevant = [item for item in entries if item.get("name") == name]
    return relevant[0] if len(relevant) == 1 else None


# Canonicalization observation transport: shared, pure byte validation.
# No model, Writer grant, Git operation or network dispatch belongs here.
BASE_BRANCH = "main"


class CanonicalizationCandidatePrError(RuntimeError):
    """Raised when a canonicalization candidate cannot be safely proposed."""


_HANDOFF_SCHEMA = "hunter-canonicalization-handoff-v1"
_HANDOFF_MEMBER = "hunter-canonicalization-handoff.json"
_OBSERVATION_MEMBER = "hunter-finding-lifecycle.json"
_HANDOFF_REPOSITORY = "fafa33/Project-Hunter"
_HANDOFF_REPO_ID = 1292945327
_HANDOFF_WORKFLOW_ID = 368226325
_HANDOFF_WORKFLOW_PATH = ".github/workflows/hunter-canonicalization-auto.yml"
_PENDING = {"PENDING_DELTA", "PENDING_ORPHAN", "PENDING_ADJUDICATION"}
_PLAN_FIELDS = {
    "state",
    "source_pr",
    "head",
    "base",
    "main",
    "branch",
    "previous_sha",
    "planning_base",
    "observations_sha256",
    "registry_sha256",
    "dispositions_sha256",
    "planned_registry_sha256",
    "planned_dispositions_sha256",
    "raw_disposition_delta",
    "integrated_proposal_ids",
    "existing_pr",
}


def _canonical_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _sha40(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def _sha64(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _object(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeError) as exc:
        raise CanonicalizationCandidatePrError("handoff JSON cannot be authenticated") from exc
    if not isinstance(value, dict):
        raise CanonicalizationCandidatePrError("handoff JSON must be an object")
    return value


def _observations(raw: bytes) -> list[dict[str, Any]]:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeError) as exc:
        raise CanonicalizationCandidatePrError("handoff observations cannot be decoded") from exc
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise CanonicalizationCandidatePrError("handoff observations must be an object list")
    return value


def make_handoff(
    plan: dict[str, Any],
    raw: bytes,
    *,
    repository: str,
    run_id: int,
    attempt: int,
    reader_sha: str,
    workflow_sha: str,
) -> dict[str, Any]:
    """A transferable observation, not a credential, decision or Writer grant."""
    state = plan.get("state")
    allowed = {"state", "source_pr", "head", "base"} if state == "DEFERRED" else _PLAN_FIELDS
    if (
        set(plan) != allowed
        or state not in _PENDING | {"DEFERRED", "NO-OP"}
        or type(plan.get("source_pr")) is not int
        or plan["source_pr"] < 1
        or not _sha40(plan.get("head"))
        or not _sha40(plan.get("base"))
        or repository != _HANDOFF_REPOSITORY
        or type(run_id) is not int
        or run_id < 1
        or type(attempt) is not int
        or attempt < 1
        or not _sha40(reader_sha)
        or not _sha40(workflow_sha)
    ):
        raise CanonicalizationCandidatePrError("handoff plan or producer identity is invalid")
    observations = _observations(raw)
    if state != "DEFERRED" and (
        not all(_sha40(plan.get(k)) for k in ("main", "planning_base"))
        or (plan["previous_sha"] is not None and not _sha40(plan["previous_sha"]))
        or not isinstance(plan["branch"], str)
        or re.fullmatch(r"fix/hunter-canonicalization-[0-9a-f]{16}", plan["branch"]) is None
        or not all(_sha64(plan.get(k)) for k in _PLAN_FIELDS if k.endswith("_sha256"))
        or plan["observations_sha256"] != _canonical_digest(observations)
        or (plan["existing_pr"] is not None and (type(plan["existing_pr"]) is not int or plan["existing_pr"] < 1))
        or type(plan["raw_disposition_delta"]) is not bool
        or not isinstance(plan["integrated_proposal_ids"], list)
        or not all(isinstance(i, str) for i in plan["integrated_proposal_ids"])
    ):
        raise CanonicalizationCandidatePrError("handoff plan exact digest or generation is invalid")
    raw_hash = hashlib.sha256(raw).hexdigest()
    identity = _canonical_digest(
        {
            "repository": repository,
            "source_pr": plan["source_pr"],
            "head": plan["head"],
            "base": plan["base"],
            "raw_observations_sha256": raw_hash,
        }
    )
    return {
        "schema": _HANDOFF_SCHEMA,
        "repository": repository,
        "run_id": run_id,
        "attempt": attempt,
        "reader_sha": reader_sha,
        "workflow_sha": workflow_sha,
        "plan": plan,
        "raw_observations_sha256": raw_hash,
        "handoff_id": identity,
    }


def _verify_handoff(
    artifact_id: int, meta: dict[str, Any], archive: bytes, run: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]], bytes]:
    """The same closed source contract for live and previously accepted bytes."""
    source = meta.get("workflow_run")
    if (
        meta.get("id") != artifact_id
        or meta.get("expired") is not False
        or not isinstance(source, dict)
        or type(source.get("id")) is not int
        or source.get("repository_id") != _HANDOFF_REPO_ID
        or source.get("head_repository_id") != _HANDOFF_REPO_ID
    ):
        raise CanonicalizationCandidatePrError("handoff artifact source identity is invalid")
    if meta.get("digest") != "sha256:" + hashlib.sha256(archive).hexdigest() or meta.get("size_in_bytes") != len(
        archive
    ):
        raise CanonicalizationCandidatePrError("handoff artifact byte digest mismatch")
    # No extraction of archive-controlled paths. The two fixed members are
    # parsed directly; any extra/duplicate member or CRC failure is refused.
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            members = bundle.namelist()
            if len(members) != 2 or set(members) != {_HANDOFF_MEMBER, _OBSERVATION_MEMBER}:
                raise CanonicalizationCandidatePrError("handoff archive member set is invalid")
            raw = bundle.read(_OBSERVATION_MEMBER)
            manifest = _object(bundle.read(_HANDOFF_MEMBER))
    except CanonicalizationCandidatePrError:
        raise
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise CanonicalizationCandidatePrError("handoff archive cannot be decoded") from exc
    plan = manifest.get("plan")
    if not isinstance(plan, dict):
        raise CanonicalizationCandidatePrError("handoff plan is missing")
    expected = make_handoff(
        plan,
        raw,
        repository=manifest.get("repository"),
        run_id=manifest.get("run_id"),
        attempt=manifest.get("attempt"),
        reader_sha=manifest.get("reader_sha"),
        workflow_sha=manifest.get("workflow_sha"),
    )
    if manifest != expected or manifest["run_id"] != source["id"]:
        raise CanonicalizationCandidatePrError("handoff artifact manifest or digest mismatch")
    repo = run.get("repository")
    head_repo = run.get("head_repository")
    if (
        run.get("id") != source["id"]
        or run.get("workflow_id") != _HANDOFF_WORKFLOW_ID
        or run.get("path") != _HANDOFF_WORKFLOW_PATH
        or run.get("run_attempt") != manifest["attempt"]
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or run.get("event") not in {"pull_request", "workflow_dispatch"}
        or not isinstance(repo, dict)
        or repo.get("id") != _HANDOFF_REPO_ID
        or repo.get("full_name") != _HANDOFF_REPOSITORY
        or not isinstance(head_repo, dict)
        or head_repo.get("id") != _HANDOFF_REPO_ID
        or run.get("head_sha") != source.get("head_sha")
        or (run.get("event") == "pull_request" and run.get("head_sha") != plan["head"])
        or (
            run.get("event") == "workflow_dispatch"
            and (run.get("head_branch") != BASE_BRANCH or run.get("head_sha") != manifest["workflow_sha"])
        )
        or meta.get("name") != f"hunter-finding-lifecycle-{plan['source_pr']}-{plan['head']}"
    ):
        raise CanonicalizationCandidatePrError("handoff trusted run provenance is invalid")
    return manifest, _observations(raw), archive
