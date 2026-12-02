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
from collections.abc import Mapping, Sequence
from typing import Any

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
_PR_NUMBER = re.compile(r"^[1-9][0-9]*$")


def handoff_artifact_name(run_id: int, attempt: int) -> str:
    return f"hunter-readiness-handoff-{run_id}-{attempt}"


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
    name = event_name if event_name is not None else event.get("name")
    if name != "workflow_run":
        return ()
    run = event.get("workflow_run")
    event_repository = event.get("repository")
    if not isinstance(run, Mapping) or not isinstance(event_repository, Mapping):
        return ()
    if event_repository.get("full_name") != repository or not _positive_int(event_repository.get("id")):
        return ()
    default_branch = event_repository.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        return ()

    workflow_name = run.get("name")
    expected_path = PRODUCER_WORKFLOWS.get(str(workflow_name))
    if expected_path is None or run.get("path") != expected_path:
        return ()
    if run.get("head_branch") != default_branch:
        return ()
    if run.get("conclusion") != "success" or run.get("status") != "completed":
        return ()
    if not _positive_int(run.get("id")) or not _positive_int(run.get("run_attempt")):
        return ()
    head = run.get("head_sha")
    if not isinstance(head, str) or _SHA40.fullmatch(head) is None:
        return ()

    run_id, attempt = int(run["id"]), int(run["run_attempt"])
    repository_id = int(event_repository["id"])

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
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            members = [item for item in bundle.infolist() if not item.is_dir()]
            if len(members) != 1 or members[0].filename != HANDOFF_FILE:
                return None
            document = json.loads(bundle.read(HANDOFF_FILE).decode("utf-8"))
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return None
    return document if isinstance(document, dict) else None


def _parse_pr_numbers(value: object) -> tuple[int, ...]:
    if isinstance(value, str):
        tokens: Sequence[object] = re.split(r"[\n,]+", value)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, Mapping)):
        tokens = value
    else:
        return ()
    numbers: set[int] = set()
    for token in tokens:
        if not isinstance(token, int) or isinstance(token, bool) or not _PR_NUMBER.fullmatch(str(token)):
            return ()
        number = int(token)
        if number > MAX_PULL_REQUEST_NUMBER:
            return ()
        numbers.add(number)
    return tuple(sorted(numbers))


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0
