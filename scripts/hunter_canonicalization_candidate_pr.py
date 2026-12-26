#!/usr/bin/env python3
"""Inspect an exact canonicalization delta without hosted Writer authority.

The CLI is read-only. The legacy proposal implementation remains for governed
owner-path recovery and regression coverage, but is not called by the CLI.
Publication requires the existing stable owner Workspace and canonical toolchain.

``docs/superpowers/specs/2026-09-23-live-dpm-knowledge-feedback-loop-design.md``
("Follow-on: closing the loop from candidate to canonical registry") states the
gap this closes precisely: ``materialize_learning_ledger`` -- the one function
with write authority over ``docs/DEFECT_REGISTRY.json`` -- "had no caller...
nothing ever turned a rendered candidate back into a change a human could
review and merge through the normal PR path." That design deliberately keeps
``materialize_learning_ledger`` free of commit/push/PR authority; this script
supplies exactly that one missing step and nothing else.

It composes the existing, unmodified ``build_learning_ledger`` and
``materialize_learning_ledger`` authorities (no new registry, persistence, or
replay semantics -- see ``scripts/hunter_canonicalize_learning.py``, which this
script calls the same way a human would) and then carries a real change
through ``local_git_push``: the same channel -- gated only by
``.githooks/pre-push`` and a verified signature from
``docs/CODE_WRITE_POLICY.json``'s ``authorized_signers`` -- every human
contribution to this repository already uses. It never touches ``main``
directly, never marks a PR ready, and never merges. Human review and Merge
Readiness apply to the resulting PR exactly like any other.

This is deliberately NOT a scheduled/unattended trigger. The design doc's own
"Requirement-by-requirement" table records that an unattended Claude Code
Remote Routine was built, fired, and found blocked by a platform limitation
(fresh/persistent sessions are provisioned without repository or GitHub
access), and that granting an always-on CI workflow ``contents: write`` over
``docs/DEFECT_REGISTRY.json`` would require an owner-authorized
``connector_write_ingress.governance_maintenance_authorizations`` grant for the
``defect-registry`` scope -- something a contribution must never self-issue
per that policy's own self-escalation boundary. This script instead assumes an
interactive or already-repo-attached caller with real git push access (a
person, or an agent session already working in this repository), which is the
channel the design doc identifies as requiring no new authorization at all.

Safety properties, all verified by the accompanying regression tests:

- writes only the existing governed knowledge surfaces ``docs/DEFECT_REGISTRY.json`` and ``docs/REVIEWER_FINDING_DISPOSITIONS.json``, inside a disposable worktree --
  the caller's own checkout and working tree are never touched;
- commits and pushes only to one fixed, dedicated branch
  (``canonicalization/defect-registry-auto``); ``main`` is never checked out
  for a commit and never pushed to;
- accumulates rather than clobbers: the worktree is built on top of the
  dedicated branch's own tip when it still carries an unmerged candidate, and
  only rebuilt fresh from ``main`` on the first run or once that candidate has
  already landed on ``main`` (detected with ``git merge-base
  --is-ancestor``). A second finding processed while the first finding's PR
  is still open therefore adds to it instead of silently overwriting it;
- opens or updates at most one Draft PR for that branch; never marks it
  ready and never merges (no command in this module can);
- idempotent: unchanged observations reproduce byte-identical registry
  content, which this script detects by comparing tree state before pushing,
  so a repeat run is a clean no-op rather than a duplicate PR or empty churn;
- race-safe between two invocations of this script: the push uses
  ``--force-with-lease`` bound to the tip this run actually fetched, so a
  second, concurrently-running invocation that moved the branch first makes
  this run's push fail closed instead of silently clobbering it. This branch
  is machine-owned and always rebuilt fresh from ``main`` plus the supplied
  observations -- it is not a merge of whatever the branch previously held,
  so it is not a safe place for a human to commit unrelated manual edits;
  the lease is a race guard between automated runs, not a promise to
  preserve content this design does not treat as an input.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import fnmatch
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import hunter_ci_impact as impact
import hunter_pre_ready_review as pre_ready

from hunter.automation.issue_agent_knowledge import KnowledgeView
from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch
from hunter.automation.workspace_sqlite_backend import WorkspaceSQLiteBackend
from hunter.evidence_intelligence import controlled_learning_integration as learning
from hunter.evidence_intelligence.incremental_knowledge_learning import (
    LearningLedgerError,
    build_learning_ledger,
)

_PREFIX = "[Hunter Canonicalization Candidate PR]"
DEDICATED_BRANCH = "canonicalization/defect-registry-auto"
ACTIVE_BRANCH_PREFIX = "fix/hunter-canonicalization-"
BASE_BRANCH = "main"
REGISTRY_RELATIVE_PATH = "docs/DEFECT_REGISTRY.json"
DISPOSITIONS_RELATIVE_PATH = "docs/REVIEWER_FINDING_DISPOSITIONS.json"
PR_TITLE = "chore(dpm): automatic defect-registry canonicalization"
# Owner-authored mission governing the canonicalization candidate lifecycle.
GOVERNING_ISSUE = "532"

#: Injectable command runner so tests never touch a real git remote or `gh`.
RunCommand = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class CanonicalizationCandidatePrError(RuntimeError):
    """Raised when a canonicalization candidate cannot be safely proposed."""


class HandoffSourceUnavailable(CanonicalizationCandidatePrError):
    """Authenticated GitHub source no longer exists; never an authorization."""


_HANDOFF_SCHEMA = "hunter-canonicalization-handoff-v1"
_INTAKE_SCHEMA = "hunter-canonicalization-intake-v1"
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
ApiBytes = Callable[[str], bytes]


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


def _github_bytes(endpoint: str) -> bytes:
    try:
        return subprocess.run(["gh", "api", endpoint], capture_output=True, check=True).stdout
    except subprocess.CalledProcessError as exc:
        # Only an explicit HTTP missing/gone response is eligible for recovery.
        # Authentication, rate limit, network and ambiguous failures stay closed.
        if re.search(rb"\(HTTP (404|410)\)\s*$", (exc.stderr or b"").strip()):
            raise HandoffSourceUnavailable("official handoff source is unavailable") from exc
        raise CanonicalizationCandidatePrError("authenticated handoff retrieval failed") from exc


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


def _source_run_id(meta: dict[str, Any]) -> int:
    source = meta.get("workflow_run")
    if not isinstance(source, dict) or type(source.get("id")) is not int or source["id"] < 1:
        raise CanonicalizationCandidatePrError("handoff artifact source identity is invalid")
    return source["id"]


def _read_live_handoff(
    artifact_id: int, *, api: ApiBytes, cached: bytes | None
) -> tuple[dict[str, Any], list[dict[str, Any]], bytes, dict[str, Any], dict[str, Any]]:
    if type(artifact_id) is not int or artifact_id < 1:
        raise CanonicalizationCandidatePrError("invalid handoff artifact ID")
    prefix = f"repos/{_HANDOFF_REPOSITORY}/actions"
    meta = _object(api(f"{prefix}/artifacts/{artifact_id}"))
    if meta.get("expired") is not False:
        raise HandoffSourceUnavailable("official handoff artifact is expired or unavailable")
    run = _object(api(f"{prefix}/runs/{_source_run_id(meta)}"))
    archive = cached if cached is not None else api(f"{prefix}/artifacts/{artifact_id}/zip")
    manifest, observations, archive = _verify_handoff(artifact_id, meta, archive, run)
    return manifest, observations, archive, meta, run


def receive_handoff(
    artifact_id: int, *, api: ApiBytes = _github_bytes, cached: bytes | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]], bytes]:
    manifest, observations, archive, _, _ = _read_live_handoff(artifact_id, api=api, cached=cached)
    return manifest, observations, archive


def _check_preserved_source(
    artifact_id: int, meta: dict[str, Any], run: dict[str, Any], archive: bytes, *, api: ApiBytes
) -> None:
    """A missing source may be recovered; a live contradiction never may."""
    prefix = f"repos/{_HANDOFF_REPOSITORY}/actions"
    # This identity is already required by the existing owner Writer route.
    # Cache recovery is never available to a hosted Reader or a different login.
    if _object(api("user")).get("login") != "fafa33":
        raise CanonicalizationCandidatePrError("intake recovery requires the existing owner Writer identity")
    current_meta, current_run = meta, run
    try:
        live_meta = _object(api(f"{prefix}/artifacts/{artifact_id}"))
    except HandoffSourceUnavailable:
        pass
    else:
        if type(live_meta.get("expired")) is not bool:
            raise CanonicalizationCandidatePrError("handoff artifact expiration is unverifiable")
        current_meta = {**live_meta, "expired": False}
        # Only expiration itself may differ; digest, identity and origin may not.
    try:
        current_run = _object(api(f"{prefix}/runs/{_source_run_id(meta)}"))
    except HandoffSourceUnavailable:
        pass
    _verify_handoff(artifact_id, current_meta, archive, current_run)
    # Both snapshots must identify the SAME source. Two independently valid
    # events (for example dispatch versus PR) are not interchangeable.
    meta_fields = ("id", "name", "digest", "size_in_bytes")
    source_fields = ("id", "repository_id", "head_repository_id", "head_sha")
    run_fields = (
        "id",
        "workflow_id",
        "path",
        "run_attempt",
        "status",
        "conclusion",
        "event",
        "head_sha",
        "head_branch",
    )
    if (
        any(current_meta.get(k) != meta.get(k) for k in meta_fields)
        or any(current_meta["workflow_run"].get(k) != meta["workflow_run"].get(k) for k in source_fields)
        or any(current_run.get(k) != run.get(k) for k in run_fields)
        or current_run["repository"].get("id") != run["repository"].get("id")
        or current_run["repository"].get("full_name") != run["repository"].get("full_name")
        or current_run["head_repository"].get("id") != run["head_repository"].get("id")
    ):
        raise CanonicalizationCandidatePrError("handoff source provenance changed")


def handoff_artifact_for_run(run_id: int, *, api: ApiBytes = _github_bytes, evidence: Path | None = None) -> int:
    """Existing Writer can consume a completion event/run ID without a human finding an artifact."""
    if type(run_id) is not int or run_id < 1:
        raise CanonicalizationCandidatePrError("invalid handoff run ID")
    try:
        response = _object(api(f"repos/{_HANDOFF_REPOSITORY}/actions/runs/{run_id}/artifacts"))
    except HandoffSourceUnavailable:
        response = {"artifacts": [], "total_count": 0}
    artifacts = response.get("artifacts")
    if not isinstance(artifacts, list) or response.get("total_count") != len(artifacts):
        raise CanonicalizationCandidatePrError("handoff artifact inventory is incomplete")
    matches = [
        item
        for item in artifacts
        if isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and re.fullmatch(r"hunter-finding-lifecycle-[1-9][0-9]*-[0-9a-f]{40}", item["name"])
        and item.get("expired") is False
    ]
    if evidence is not None:
        index = evidence / f"run-{run_id}.json"
        if index.exists() or index.is_symlink():
            entry = _object(_private_read(index))
            ident = entry.get("artifact_id")
            if (
                set(entry) != {"artifact_id", "run_id"}
                or entry["run_id"] != run_id
                or type(ident) is not int
                or ident < 1
            ):
                raise CanonicalizationCandidatePrError("preserved run index is invalid")
            proof_path = evidence / f"{ident}.intake.json"
            if proof_path.exists() or proof_path.is_symlink():
                proof = _object(_private_read(proof_path))
                metadata = proof.get("metadata")
                if (
                    proof.get("artifact_id") != ident
                    or not isinstance(metadata, dict)
                    or _source_run_id(metadata) != run_id
                    or any(item.get("id") != ident for item in matches)
                    or len(matches) > 1
                ):
                    raise CanonicalizationCandidatePrError("preserved run index disagrees with intake or live source")
                return ident
            # A crash before the final acceptance marker never grants authority.
            if not matches:
                raise HandoffSourceUnavailable("official handoff unavailable before durable intake")
    if len(matches) != 1 or type(matches[0].get("id")) is not int or matches[0]["id"] < 1:
        raise CanonicalizationCandidatePrError("run has no unique canonicalization handoff artifact")
    return matches[0]["id"]


def _atomic_evidence_write(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=".canonicalization-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        parent_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        Path(name).unlink(missing_ok=True)


def prepare_knowledge_bytes(root: Path, old: dict[str, bytes], new: dict[str, bytes]) -> str:
    """Resume exact old/new files, never overwrite unrelated or conflicting edits."""
    allowed = {REGISTRY_RELATIVE_PATH, DISPOSITIONS_RELATIVE_PATH}
    if set(old) != allowed or set(new) != allowed:
        raise CanonicalizationCandidatePrError("handoff preparation only permits existing knowledge paths")
    current = {}
    for rel in sorted(allowed):
        target = root / rel
        if target.is_symlink() or not target.resolve().is_relative_to(root.resolve()) or target.parent.is_symlink():
            raise CanonicalizationCandidatePrError("handoff preparation path escapes workspace")
        actual = target.read_bytes()
        if actual not in (old[rel], new[rel]):
            raise CanonicalizationCandidatePrError("handoff preparation contains different existing content")
        current[rel] = actual
    changed = False
    for rel in sorted(allowed):
        if current[rel] != new[rel]:
            _atomic_evidence_write(root / rel, new[rel])
            changed = True
    return "PREPARED" if changed else "ALREADY_PREPARED"


def _bound_writer_identity() -> tuple[str, str]:
    """The authorization-bound writer identity canonicalization commits must carry.

    Canonicalization content is recorded through the owner's ``local_git_push`` channel, whose
    ambient git identity must not be trusted: an unbound name/email pair on the runner is correctly
    refused by the canonical pre-push hook, which only admits ``docs/CODE_WRITE_POLICY.json``
    ``writer_identity_binding`` identities. Resolve the bound owner identity from the policy instead
    and fail closed if it is not declared, so an unbound commit can never be produced.
    """

    import hunter_writer_provenance as provenance

    binding, error = provenance.load_binding()
    if binding is None:
        raise CanonicalizationCandidatePrError(f"cannot resolve the authorization-bound writer identity: {error}")
    writer = binding.identity_for("fafa33")
    if writer is None:
        raise CanonicalizationCandidatePrError(
            "CODE_WRITE_POLICY writer_identity_binding does not bind the owner login 'fafa33'; "
            "refusing to record a canonicalization commit under an unbound identity"
        )
    return writer.canonical_name, writer.canonical_email


@dataclass(frozen=True)
class CanonicalizationPlan:
    """The pure, git-free decision of what this run would do."""

    changed: bool
    integrated_proposal_ids: tuple[str, ...]
    skipped_items: int
    registry_bytes: bytes
    pending_adjudication: int = 0


def _default_run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    # The workflow's GH_TOKEN is intentionally read-only for GraphQL lookups.
    # A Draft PR creation is a separate, owner-authorized write operation:
    # never let the read-only workflow token shadow the runner's configured
    # gh credential. If no authorized credential exists, gh fails closed.
    env = os.environ.copy()
    if tuple(command[:3]) in {("gh", "pr", "create"), ("gh", "api", "user")}:
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
    return subprocess.run(  # noqa: S603 - command list is always literal/argv, never shell text
        list(command), check=True, capture_output=True, text=True, env=env
    )


def compute_plan(
    *,
    pr: int,
    head: str,
    base: str,
    observations: list[dict[str, object]],
    origin_registry_bytes: bytes,
    verified_knowledge: KnowledgeView | None = None,
) -> CanonicalizationPlan:
    """Compute the canonicalization delta against a supplied registry snapshot.

    Pure and git-free: no filesystem outside a private temp registry copy, no
    subprocess, no network. Reuses the same ``build_learning_ledger`` /
    ``materialize_learning_ledger`` authorities the manual CLI uses, so the
    decision here is byte-identical to what a human running
    ``scripts/hunter_canonicalize_learning.py`` locally would get for the same
    observations and the same base registry snapshot.
    """

    with tempfile.TemporaryDirectory(prefix="hunter-canonicalization-plan-") as scratch:
        scratch_path = Path(scratch)
        registry_path = scratch_path / "DEFECT_REGISTRY.json"
        ledger_path = scratch_path / "hunter-learning-ledger.json"
        registry_path.write_bytes(origin_registry_bytes)

        # The ledger must be built against the exact same registry snapshot it
        # is later replayed against (`registry_path`, holding
        # `origin_registry_bytes`) -- never against whatever
        # `learning.CANONICAL_DEFECT_REGISTRY` happens to point at on disk
        # right now. Building it against a different snapshot than the one
        # `materialize_learning_ledger` replays against would bind the
        # proposal's `registry_digest` to the wrong content and fail closed
        # with "stale registry snapshot" the moment the two diverge (as they
        # do once `origin_registry_bytes` is an accumulated candidate rather
        # than the pristine on-disk registry).
        try:
            ledger = build_learning_ledger(pr, head, base, observations, registry_path)
        except LearningLedgerError as exc:
            raise CanonicalizationCandidatePrError(f"observations rejected: {exc}") from exc
        ledger_path.write_text(json.dumps(ledger, sort_keys=True, indent=2), encoding="utf-8")

        original_registry = learning.CANONICAL_DEFECT_REGISTRY
        original_ledger = learning.CANONICAL_LEARNING_LEDGER
        learning.CANONICAL_DEFECT_REGISTRY = registry_path
        learning.CANONICAL_LEARNING_LEDGER = ledger_path
        try:
            result = (
                learning.materialize_learning_ledger(dry_run=False)
                if verified_knowledge is None
                else learning.materialize_learning_ledger(dry_run=False, verified_knowledge=verified_knowledge)
            )
        except learning.ControlledLearningIntegrationError as exc:
            raise CanonicalizationCandidatePrError(f"canonicalization rejected: {exc}") from exc
        finally:
            learning.CANONICAL_DEFECT_REGISTRY = original_registry
            learning.CANONICAL_LEARNING_LEDGER = original_ledger

        final_bytes = registry_path.read_bytes() if result.changed else origin_registry_bytes
        return CanonicalizationPlan(
            changed=result.changed,
            integrated_proposal_ids=result.integrated_proposal_ids,
            skipped_items=result.skipped_items,
            registry_bytes=final_bytes,
            pending_adjudication=result.pending_adjudication,
        )


def capture_reviewer_findings(
    *, observations: list[dict[str, object]], origin_bytes: bytes
) -> tuple[bytes, tuple[str, ...]]:
    """Append authenticated review observations as unvalidated durable findings.

    Capture is deliberately weaker than validation: seeing an authority-review
    finding is enough to make it impossible to disappear, but never enough to
    call it confirmed/resolved.  Validation/canonicalization remains governed by
    the existing replayable evidence path. Stable provider event identity makes
    duplicate review events a byte-identical no-op.

    The captured record also carries the finding's own substantive content
    (message, and path/line when the observation has them) under
    ``finding_evidence``. Provenance alone (reviewer/PR/event id/source SHA) is
    not enough: the transient lifecycle artifact that also holds this content
    expires after 90 days, and the source GitHub comment can itself be deleted
    (Codex P1, PR #530) -- without this, the durable RFD record would outlive
    every copy of what the finding actually said.
    """
    try:
        document = json.loads(origin_bytes)
    except json.JSONDecodeError as exc:
        raise CanonicalizationCandidatePrError("reviewer disposition registry is unreadable") from exc
    findings = document.get("findings") if isinstance(document, dict) else None
    if document.get("version") != 1 or not isinstance(findings, list):
        raise CanonicalizationCandidatePrError("reviewer disposition registry is malformed")
    existing = {str(item.get("id")) for item in findings if isinstance(item, dict)}
    added: list[str] = []
    for observation in observations:
        if observation.get("source") != "github-review" or observation.get("provider") != "github-review":
            continue
        event_id = observation.get("event_id")
        # Only inline comments are findings; overview reviews are not.
        if not isinstance(event_id, str) or not event_id.startswith("review-comment-"):
            continue
        reviewer = observation.get("reviewer")
        source_pr = observation.get("source_pr")
        message = observation.get("message")
        if (
            not isinstance(event_id, str)
            or not event_id.strip()
            or not isinstance(reviewer, str)
            or not reviewer.strip()
            or type(source_pr) is not int
            or not isinstance(message, str)
            or not message.strip()
        ):
            raise CanonicalizationCandidatePrError("review finding capture evidence is malformed")
        finding_id = f"RFD-AUTO-{source_pr}-{event_id}"
        if finding_id in existing:
            continue
        source_head = observation.get("source_event_head_sha") or observation.get("reviewed_head_sha")
        finding_evidence: dict[str, object] = {"message": message}
        path = observation.get("path")
        if path is not None:
            finding_evidence["path"] = path
        line = observation.get("line")
        if line is not None:
            finding_evidence["line"] = line
        findings.append(
            {
                "id": finding_id,
                "source_provenance": {
                    "reviewer": reviewer,
                    "pr_number": source_pr,
                    "reference": f"GitHub authority review event {event_id}; source_head={source_head}",
                },
                "finding_evidence": finding_evidence,
                "validation_state": "unvalidated",
            }
        )
        existing.add(finding_id)
        added.append(finding_id)
    rendered = (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode()
    return rendered, tuple(added)


def _run(run: RunCommand, command: Sequence[str], *, what: str) -> str:
    try:
        completed = run(command)
    except subprocess.CalledProcessError as exc:
        raise CanonicalizationCandidatePrError(f"{what} failed: {exc.stderr or exc}") from exc
    return completed.stdout


def _preventive_failure_detail(record: dict[str, Any]) -> str:
    """Keep nested gate failures actionable without dumping the evidence receipt."""
    inputs = record.get("test_inputs", [])
    if not isinstance(inputs, list):
        inputs = []
    failed = [row for row in inputs if isinstance(row, dict) and row.get("outcome") != "executed"]
    details = []
    for row in failed:
        selector = row.get("selector")
        if (
            not isinstance(selector, str)
            or len(selector) > 160
            or ".." in selector
            or re.fullmatch(r"tests/[A-Za-z0-9_./-]+\.py::[A-Za-z0-9_:]+", selector) is None
        ):
            continue
        line = row.get("failure_line")
        status = row.get("pytest_returncode")
        entry = selector
        if type(line) is int and 0 < line <= 1_000_000:
            entry += f" line {line}"
        if type(status) is int and 0 <= status <= 255:
            entry += f" (pytest exit {status})"
        details.append(entry)
        if len(details) == 3:
            break
    return f"{len(failed)} unsuccessful inputs: " + ("; ".join(details) or "no attributable selector")


def _write_governed_review_request(run: RunCommand, worktree: Path, main_sha: str) -> None:
    """Bind the request to the GitHub Issue, never to inherited branch JSON."""
    raw = _run(
        run,
        ["gh", "issue", "view", GOVERNING_ISSUE, "--json", "body", "--jq", ".body"],
        what="read governing Issue acceptance criteria",
    )
    criteria = pre_ready.parse_issue_acceptance_criteria(raw)
    if not criteria:
        raise CanonicalizationCandidatePrError(
            f"governing Issue #{GOVERNING_ISSUE} has no verifiable acceptance criteria"
        )
    head = _run(run, ["git", "-C", str(worktree), "rev-parse", "HEAD"], what="resolve candidate head").strip()
    inherited = worktree / pre_ready.REVIEW_RELATIVE_PATH
    # Existing review requests are not evidence of this candidate's mission.
    previous = json.loads(inherited.read_text()) if inherited.exists() else {}
    dimensions = (previous.get("claims") or {}).get("adversarial_dimensions", [])
    dimensions = sorted(set(dimensions) | set(pre_ready.REQUIRED_ADVERSARIAL_DIMENSIONS))
    changes = pre_ready.local_changes(main_sha, head, cwd=worktree)
    families, error = pre_ready.load_families(worktree / pre_ready.REGISTRY_RELATIVE_PATH)
    if error:
        raise CanonicalizationCandidatePrError(error)
    applicable = pre_ready.applicable_family_ids(families, tuple(change.path for change in changes))
    obligations, obligation_error = impact.load_obligations(worktree)
    if obligation_error:
        raise CanonicalizationCandidatePrError("preventive registry blocked: " + obligation_error)
    required = tuple(item for item in obligations if set(item["families"]) & set(applicable))
    # Use the same exact-content/JUnit executor as pre-push. Consumer contracts
    # run at pre-push; recursively invoking this producer's integration tests
    # while producing their own fixture would not be independent evidence.
    record, code = impact.execute_obligations(worktree, required, include_consumers=False)
    if code:
        raise CanonicalizationCandidatePrError(
            "preventive selectors failed or missing: " + _preventive_failure_detail(record)
        )
    evidence = {
        family: "Executed committed regressions: "
        + ", ".join(selector for item in required if family in item["families"] for selector in item["selectors"])
        + "; content="
        + record["content_identity"]
        + "; evidence_digest="
        + record["evidence_digest"]
        for family in applicable
        if any(family in item["families"] for item in required)
    }
    records = [
        {
            "id": f"AC-{index:02d}",
            "criterion": criterion,
            "verdict": (
                "satisfied"
                if "automatic finding-to-canonical-knowledge lifecycle" in criterion.lower()
                else "not-applicable"
            ),
            "evidence": (
                "The candidate branch contains the governed canonical registry delta; "
                "external review and merge remain separate gates."
                if "automatic finding-to-canonical-knowledge lifecycle" in criterion.lower()
                else "This candidate does not establish the broader mission criterion; it remains open under Issue #532."
            ),
        }
        for index, criterion in enumerate(criteria, 1)
    ]
    if not any(item["verdict"] == "satisfied" for item in records):
        raise CanonicalizationCandidatePrError("no governing Issue criterion applies to canonicalization")
    judgement = {
        "acceptance_criteria": records,
        "defect_families": [
            {
                "family": family,
                "outcome": "clear",
                "evidence": evidence.get(family, "Requested independent review; no reviewer approval asserted."),
            }
            for family in applicable
        ],
        "findings": [],
        "adversarial_dimensions": dimensions,
    }
    try:
        pre_ready.finalize_writer_review_request(
            issue=GOVERNING_ISSUE,
            base=main_sha,
            head=head,
            base_ref=BASE_BRANCH,
            judgement=judgement,
            cwd=worktree,
            issue_criteria=criteria,
        )
    except ValueError as exc:
        raise CanonicalizationCandidatePrError(str(exc)) from exc


def _recoverable_candidate_delta(run: RunCommand, root: str, main_sha: str, previous_sha: str) -> bool:
    """Reject stale squash-merged branches and non-knowledge orphan recovery.

    An ancestry test alone cannot identify a squash merge: the old tip is
    unreachable even when all its knowledge changes landed on main.
    """
    merge_base = _run(
        run,
        ["git", "-C", root, "merge-base", main_sha, previous_sha],
        what="resolve candidate fork point",
    ).strip()
    introduced = set(
        _run(
            run,
            ["git", "-C", root, "diff", "--name-only", merge_base, previous_sha],
            what="inspect candidate-introduced paths",
        ).splitlines()
    )
    knowledge_paths = {REGISTRY_RELATIVE_PATH, DISPOSITIONS_RELATIVE_PATH}
    allowed = knowledge_paths | {pre_ready.REVIEW_RELATIVE_PATH}
    unexpected = introduced - allowed
    if unexpected:
        raise CanonicalizationCandidatePrError(
            "orphan canonicalization branch contains non-knowledge changes: " + ", ".join(sorted(unexpected))
        )
    # Compare *contents* with current main independently: the old candidate
    # may be unreachable after a squash merge but carry no new knowledge.
    remaining = set(
        _run(
            run,
            ["git", "-C", root, "diff", "--name-only", main_sha, previous_sha, "--", *sorted(knowledge_paths)],
            what="verify remaining candidate knowledge content",
        ).splitlines()
    )
    return bool(introduced & knowledge_paths and remaining)


def _remote_branch_tree(run: RunCommand, worktree: Path, sha: str) -> str:
    output = _run(run, ["git", "-C", str(worktree), "rev-parse", f"{sha}^{{tree}}"], what="resolve remote tree")
    return output.strip()


def _is_ancestor(run: RunCommand, root: str, ancestor_sha: str, descendant_sha: str) -> bool:
    """True when ``ancestor_sha`` is reachable from ``descendant_sha``.

    Decides whether the dedicated branch's previous tip has already been
    fully incorporated into ``main`` (a stale branch nothing depends on
    anymore, safe to rebuild fresh) or still carries an unmerged candidate
    proposal (must be built ON TOP of, never replaced -- otherwise a second
    finding processed before the first one's PR merges would silently
    overwrite the first finding's proposal instead of accumulating both,
    which is exactly the "concurrent processing must not lose evidence"
    property this script has to hold). Exit code 1 from
    ``git merge-base --is-ancestor`` means "not an ancestor" and is an
    expected outcome, not a failure; any other nonzero exit is a real error.
    """

    try:
        run(["git", "-C", root, "merge-base", "--is-ancestor", ancestor_sha, descendant_sha])
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return False
        raise CanonicalizationCandidatePrError(f"ancestor check failed: {exc.stderr or exc}") from exc
    return True


def _open_candidate_pr(run: RunCommand, *, pr: int, extra_body: str, branch: str = DEDICATED_BRANCH) -> str:
    body = (
        "Automatic canonicalization candidate, opened by "
        "`scripts/hunter_canonicalization_candidate_pr.py` per "
        "`docs/superpowers/specs/2026-09-23-live-dpm-knowledge-feedback-loop-design.md`.\n\n"
        f"{extra_body}\n"
        f"- source PR: #{pr}\n\n"
        "This PR only ever touches the governed knowledge surfaces `docs/DEFECT_REGISTRY.json` and "
        "`docs/REVIEWER_FINDING_DISPOSITIONS.json`; canonical family changes carry the unmodified output "
        "of `materialize_learning_ledger`, while raw authority-review findings are captured as unvalidated evidence. "
        "It never self-merges; normal Hunter governance/review and human merge approval apply."
    )
    return _run(
        run,
        [
            "gh",
            "pr",
            "create",
            "--base",
            BASE_BRANCH,
            "--head",
            branch,
            "--draft",
            "--title",
            PR_TITLE,
            "--body",
            body,
        ],
        what="open candidate PR",
    )


def _source_pr_is_merged(run: RunCommand, pr: int) -> bool:
    """Return true only after the source PR has actually merged.

    Review events may collect evidence while work is still changing, but they
    must never create follow-on work behind an open source PR.
    """
    output = _run(
        run,
        ["gh", "pr", "view", str(pr), "--json", "state,mergedAt", "--jq", '.state + " " + (.mergedAt // "")'],
        what="check source PR lifecycle",
    )
    state, _, merged_at = output.strip().partition(" ")
    return state == "MERGED" and bool(merged_at)


def _merged_candidate_tip(run: RunCommand, branch: str, previous_sha: str) -> bool:
    """A squash-merged historical branch is not an orphan to resurrect.

    Require GitHub's merged PR evidence bound to the exact remote branch tip;
    a similarly named or older merged PR cannot excuse a newer unmerged tip.
    """
    output = _run(
        run,
        [
            "gh",
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "merged",
            "--limit",
            "100",
            "--json",
            "headRefOid",
            "--jq",
            ".[].headRefOid",
        ],
        what="check merged candidate branch identity",
    )
    return previous_sha in output.splitlines()


def _existing_open_pr_number(run: RunCommand, branch: str) -> int | None:
    # Do not trust unqualified --head: a fork can use the same branch name.
    output = _run(
        run,
        [
            "gh",
            "pr",
            "list",
            "--state",
            "open",
            "--limit",
            "100",
            "--json",
            "number,headRefName,isCrossRepository,headRepositoryOwner,baseRefName",
            "--jq",
            '.[] | select(.headRefName == "'
            + branch
            + '" and .isCrossRepository == false and .headRepositoryOwner.login == "fafa33" and .baseRefName == "main") | .number',
        ],
        what="check trusted same-repository candidate PR",
    )
    numbers = output.splitlines()
    if len(numbers) > 1:
        raise CanonicalizationCandidatePrError("ambiguous owner candidate PR")
    return int(numbers[0]) if numbers else None


def _remote_generation_sha(run: RunCommand, root: str, repo: str, branch: str) -> str:
    output = _run(
        run, ["git", "-C", root, "ls-remote", "--heads", repo, branch], what="resolve remote candidate generation"
    )
    rows = output.splitlines()
    if len(rows) != 1 or not rows[0].endswith("refs/heads/" + branch):
        raise CanonicalizationCandidatePrError("ambiguous candidate remote ref")
    return rows[0].split()[0]


def _candidate_remote_generations(run: RunCommand, root: str, repo: str) -> list[str]:
    output = _run(
        run,
        ["git", "-C", root, "ls-remote", "--heads", repo, ACTIVE_BRANCH_PREFIX + "*"],
        what="discover existing owner-repository candidate branches",
    )
    return sorted(
        {
            line.split("refs/heads/", 1)[1]
            for line in output.splitlines()
            if "refs/heads/" in line and line.split("refs/heads/", 1)[1].startswith(ACTIVE_BRANCH_PREFIX)
        }
    )


def propose(
    *,
    pr: int,
    head: str,
    base: str,
    observations: list[dict[str, object]],
    repo: str,
    repo_root: Path | None = None,
    run: RunCommand = _default_run,
    read_only: bool = False,
    handoff: dict[str, Any] | None = None,
    prepare: bool = False,
    api: ApiBytes = _github_bytes,
    accept_intake: Callable[[], None] | None = None,
    verified_knowledge_loader: Callable[[], KnowledgeView] | None = None,
    prepare_guard: Callable[[Path, dict[str, Any]], AbstractContextManager[None]] | None = None,
) -> str:
    """Compute the canonicalization delta and, if any, propose it as one Draft PR.

    Every git/gh operation happens inside a disposable worktree built fresh
    from the current ``origin/main`` tip; the caller's own checkout is never
    touched, and neither ``main`` nor any path other than
    ``docs/DEFECT_REGISTRY.json`` is ever written by this function.

    ``repo_root`` is the repository whose object store/worktree list is used
    (defaults to the current working directory, matching this repository's
    other repo-root-assuming scripts). Every git invocation is explicitly
    bound to it with ``-C`` rather than relying on process cwd, so a caller
    (or a test) can point this at an isolated checkout without disturbing
    whatever repository the calling process happens to be sitting in.
    """

    root = str(repo_root) if repo_root is not None else "."
    if prepare and (not read_only or handoff is None):
        raise CanonicalizationCandidatePrError("writer preparation requires an authenticated handoff")

    # Anti-PR-sprawl invariant: review activity on work that is still open may
    # collect/upload evidence, but it must not create branches, commits, pushes,
    # or follow-on PRs. Canonicalization is continuation work and starts only
    # after the source PR has actually merged.
    if read_only:
        identity = _run(
            run,
            ["gh", "pr", "view", str(pr), "--json", "state,mergedAt,headRefOid,baseRefOid"],
            what="authenticate exact source PR",
        )
        try:
            source = json.loads(identity)
            if not isinstance(source, dict) or source.get("headRefOid") != head or source.get("baseRefOid") != base:
                raise ValueError("revision mismatch")
        except (ValueError, TypeError) as exc:
            raise CanonicalizationCandidatePrError("source PR exact HEAD/Base cannot be authenticated") from exc
        if source.get("state") != "MERGED" or not source.get("mergedAt"):
            return json.dumps({"state": "DEFERRED", "source_pr": pr, "head": head, "base": base}, sort_keys=True)
    elif not _source_pr_is_merged(run, pr):
        return f"{_PREFIX} DEFERRED: source PR #{pr} is not merged; evidence only, no follow-on work created."

    with tempfile.TemporaryDirectory(prefix="hunter-canonicalization-worktree-") as scratch:
        worktree = Path(scratch) / "worktree"
        _run(run, ["git", "-C", root, "fetch", repo, BASE_BRANCH], what="fetch base branch")
        main_sha = _run(run, ["git", "-C", root, "rev-parse", "FETCH_HEAD"], what="resolve base branch tip").strip()
        if handoff is not None:
            # The artifact is merely transport. Re-anchor both executed trusted
            # revisions in current main, independently of the manifest.
            reader_sha, workflow_sha = handoff["reader_sha"], handoff["workflow_sha"]
            if not all(_sha40(sha) and _is_ancestor(run, root, sha, main_sha) for sha in (reader_sha, workflow_sha)):
                raise CanonicalizationCandidatePrError("handoff producer is not in trusted main history")
            if _run(
                run,
                ["git", "-C", root, "show", f"{reader_sha}:{_HANDOFF_WORKFLOW_PATH}"],
                what="verify reader workflow",
            ) != _run(
                run,
                ["git", "-C", root, "show", f"{workflow_sha}:{_HANDOFF_WORKFLOW_PATH}"],
                what="verify executed workflow definition",
            ):
                raise CanonicalizationCandidatePrError("handoff workflow definition is not bound to reader checkout")

        # A single active generation is shared by all source PRs. After merge,
        # the next generation is named from the new main tip. Unlike the old
        # fixed branch, no generation ever requires a non-fast-forward push.
        remote_generations = _candidate_remote_generations(run, root, repo)
        active = [name for name in remote_generations if _existing_open_pr_number(run, name) is not None]
        orphans = [
            name
            for name in remote_generations
            if name not in active
            and not _merged_candidate_tip(run, name, _remote_generation_sha(run, root, repo, name))
        ]
        if len(active) > 1 or len(orphans) > 1 or (active and orphans):
            raise CanonicalizationCandidatePrError("ambiguous canonicalization generations; refusing new proposal")
        branch = (active or orphans or [ACTIVE_BRANCH_PREFIX + main_sha[:16]])[0]

        # Best-effort: the dedicated branch may not exist yet (first run ever).
        # Fetching it (rather than only `ls-remote`) also pulls its tree/blob
        # objects into this repository's shared object store, which the
        # disposable worktree created below needs in order to resolve
        # `<previous_sha>^{tree}` locally for the idempotency check.
        previous_sha: str | None = None
        # An absent ref is established by authenticated ls-remote, not by an
        # arbitrary fetch exception (which could be authentication or I/O).
        remote_ref = _run(
            run,
            ["git", "-C", root, "ls-remote", "--heads", repo, branch],
            what="authenticate dedicated branch presence",
        ).splitlines()
        if remote_ref:
            if len(remote_ref) != 1 or not remote_ref[0].endswith("refs/heads/" + branch):
                raise CanonicalizationCandidatePrError("ambiguous candidate remote ref")
            observed_tip = remote_ref[0].split()[0]
            if re.fullmatch(r"[0-9a-f]{40}", observed_tip) is None:
                raise CanonicalizationCandidatePrError("invalid candidate remote ref")
            _run(run, ["git", "-C", root, "fetch", repo, branch], what="fetch dedicated branch")
            previous_sha = _run(
                run, ["git", "-C", root, "rev-parse", "FETCH_HEAD"], what="resolve dedicated branch tip"
            ).strip()
            if previous_sha != observed_tip:
                raise CanonicalizationCandidatePrError("candidate remote ref changed during fetch")
        elif branch in remote_generations:
            raise CanonicalizationCandidatePrError("candidate remote ref disappeared during inspection")

        # A merged PR can leave a squash-unreachable branch with historical
        # implementation changes. Never treat that exact merged tip as a live
        # orphan or use it as the next proposal base. Preserve its SHA for the
        # later compare-and-swap push lease.
        historical_merged_tip = (
            previous_sha is not None
            and _existing_open_pr_number(run, branch) is None
            and _merged_candidate_tip(run, branch, previous_sha)
        )

        # Accumulate onto the dedicated branch's own tip when it still carries
        # an unmerged candidate (not yet an ancestor of main); rebuild fresh
        # from main only for the first run ever, or once the branch's prior
        # content has already landed on main. Basing this unconditionally on
        # `main_sha` would let a second finding silently overwrite a first,
        # still-unmerged finding's proposal on the same branch/PR.
        base_sha = main_sha
        if (
            previous_sha is not None
            and not historical_merged_tip
            and not _is_ancestor(run, root, previous_sha, main_sha)
        ):
            # A squash-merged candidate is not a Git ancestor of main. Only
            # accumulate a branch that still carries actual knowledge changes.
            if _recoverable_candidate_delta(run, root, main_sha, previous_sha):
                base_sha = previous_sha

        _run(
            run,
            ["git", "-C", root, "worktree", "add", "--detach", str(worktree), base_sha],
            what="create disposable worktree",
        )
        try:
            registry_path = worktree / REGISTRY_RELATIVE_PATH
            dispositions_path = worktree / DISPOSITIONS_RELATIVE_PATH
            captured_bytes, captured_ids = capture_reviewer_findings(
                observations=observations, origin_bytes=dispositions_path.read_bytes()
            )
            dispositions_changed = captured_bytes != dispositions_path.read_bytes()
            plan = compute_plan(
                pr=pr,
                head=head,
                base=base,
                observations=observations,
                origin_registry_bytes=registry_path.read_bytes(),
            )
            if read_only:
                # The isolated reader has no publication authority. Even a
                # recoverable orphan must be handed to the existing owner path.
                existing_pr = _existing_open_pr_number(run, branch) if previous_sha is not None else None
                orphan = (
                    previous_sha is not None
                    and not historical_merged_tip
                    and not _is_ancestor(run, root, previous_sha, main_sha)
                    and _recoverable_candidate_delta(run, root, main_sha, previous_sha)
                    and existing_pr is None
                )
                state = (
                    "PENDING_ORPHAN"
                    if orphan
                    else (
                        "PENDING_DELTA"
                        if plan.changed
                        else "PENDING_ADJUDICATION" if dispositions_changed or plan.pending_adjudication else "NO-OP"
                    )
                )
                current_plan = {
                    "state": state,
                    "source_pr": pr,
                    "head": head,
                    "base": base,
                    "main": main_sha,
                    "branch": branch,
                    "previous_sha": previous_sha,
                    "planning_base": base_sha,
                    "existing_pr": existing_pr,
                    "observations_sha256": _canonical_digest(observations),
                    "registry_sha256": hashlib.sha256(registry_path.read_bytes()).hexdigest(),
                    "dispositions_sha256": hashlib.sha256(dispositions_path.read_bytes()).hexdigest(),
                    "planned_registry_sha256": hashlib.sha256(plan.registry_bytes).hexdigest(),
                    "planned_dispositions_sha256": hashlib.sha256(captured_bytes).hexdigest(),
                    "raw_disposition_delta": dispositions_changed,
                    "integrated_proposal_ids": list(plan.integrated_proposal_ids),
                }
                if handoff is None:
                    return json.dumps(current_plan, sort_keys=True)
                previous = handoff["plan"]
                # If the world changed, re-derive; never treat stale plan as
                # permission to materialize. A prior artifact may already have
                # landed or become an orphan without any repeat publication.
                same_snapshot = all(
                    previous.get(k) == current_plan[k]
                    for k in (
                        "main",
                        "previous_sha",
                        "planning_base",
                        "branch",
                        "registry_sha256",
                        "dispositions_sha256",
                    )
                )
                if same_snapshot and any(
                    previous.get(k) != current_plan[k]
                    for k in (
                        "planned_registry_sha256",
                        "planned_dispositions_sha256",
                        "observations_sha256",
                    )
                ):
                    raise CanonicalizationCandidatePrError("independent handoff re-derivation disagrees with producer")
                # Accept the independently reproduced Reader bytes before
                # loading newer signed knowledge. A legitimate receipt may
                # change the replan without changing the authentic old plan.
                if accept_intake is not None:
                    accept_intake()
                if verified_knowledge_loader is not None:
                    verified_view = verified_knowledge_loader()
                    plan = compute_plan(
                        pr=pr,
                        head=head,
                        base=base,
                        observations=observations,
                        origin_registry_bytes=registry_path.read_bytes(),
                        verified_knowledge=verified_view,
                    )
                    state = (
                        "PENDING_ORPHAN"
                        if orphan
                        else (
                            "PENDING_DELTA"
                            if plan.changed
                            else (
                                "PENDING_ADJUDICATION" if dispositions_changed or plan.pending_adjudication else "NO-OP"
                            )
                        )
                    )
                    current_plan.update(
                        state=state,
                        planned_registry_sha256=hashlib.sha256(plan.registry_bytes).hexdigest(),
                        integrated_proposal_ids=list(plan.integrated_proposal_ids),
                    )
                exact_target_present = all(
                    previous.get(planned) == current_plan[current]
                    for planned, current in (
                        ("planned_registry_sha256", "registry_sha256"),
                        ("planned_dispositions_sha256", "dispositions_sha256"),
                    )
                )
                if orphan:
                    action = "RECOVER_EXISTING_PR"
                elif (
                    verified_knowledge_loader is not None
                    and previous.get("state") == "PENDING_ADJUDICATION"
                    and state == "NO-OP"
                    and observations
                    and all(isinstance(item.get("owner_adjudication"), dict) for item in observations)
                    and plan.pending_adjudication == plan.skipped_items == 0
                    and base_sha == main_sha
                ):
                    # The signed re-derivation has checked every scoped
                    # proposal's already-integrated canonical source.
                    action = "CANONICALIZED"
                elif state == "PENDING_ADJUDICATION" or (
                    previous.get("state") == "PENDING_ADJUDICATION" and state == "NO-OP"
                ):
                    action = "AWAITING_ADJUDICATION"
                elif state == "PENDING_DELTA":
                    action = "PREPARE_DELTA"
                elif previous.get("state") in {"PENDING_DELTA", "PENDING_ORPHAN"}:
                    # No change alone is not proof of completion (an intervening
                    # registry change might have made a proposal unapplicable).
                    action = (
                        "ALREADY_REPRESENTED"
                        if exact_target_present and existing_pr is not None
                        else (
                            "CANONICALIZED"
                            if exact_target_present and base_sha == main_sha
                            else "AWAITING_REVALIDATION"
                        )
                    )
                else:
                    action = "NO-OP"
                preparation = None
                if (
                    prepare
                    and (plan.changed or dispositions_changed)
                    and state in {"PENDING_DELTA", "PENDING_ADJUDICATION"}
                ):
                    _verify_writer_workspace(Path(root), current_plan, run=run, api=api)
                    guard = prepare_guard(Path(root), current_plan) if prepare_guard is not None else nullcontext()
                    with guard:
                        preparation = prepare_knowledge_bytes(
                            Path(root),
                            {
                                REGISTRY_RELATIVE_PATH: registry_path.read_bytes(),
                                DISPOSITIONS_RELATIVE_PATH: dispositions_path.read_bytes(),
                            },
                            {REGISTRY_RELATIVE_PATH: plan.registry_bytes, DISPOSITIONS_RELATIVE_PATH: captured_bytes},
                        )
                return json.dumps(
                    {
                        "handoff_id": handoff["handoff_id"],
                        "action": action,
                        "same_snapshot": same_snapshot,
                        "plan": current_plan,
                        "preparation": preparation,
                        "publication_authorized": False,
                    },
                    sort_keys=True,
                )
            # Raw review lifecycle evidence is preserved by the workflow artifact.
            # It is not, by itself, justification for repository churn. A canonical
            # PR requires at least one replayable proposal that changes the registry.
            if plan.pending_adjudication and not plan.changed and not dispositions_changed:
                return "PENDING_ADJUDICATION"
            if not plan.changed and not dispositions_changed:
                # Codex P1 (PR #530): if a *prior* run's push succeeded but it
                # then crashed, or its own `gh` call failed, before opening a
                # PR, the dedicated branch already carries real unmerged
                # content with nothing representing it. Every later run would
                # otherwise keep computing "no new content" against that same
                # content and return NO-OP forever, silently orphaning the
                # branch. Reconcile it here: if the branch is real, unmerged,
                # and has no open PR, open one for it -- no new commit needed.
                if (
                    previous_sha is not None
                    and not historical_merged_tip
                    and not _is_ancestor(run, root, previous_sha, main_sha)
                    and _recoverable_candidate_delta(run, root, main_sha, previous_sha)
                ):
                    if _existing_open_pr_number(run, branch) is None:
                        create_output = _open_candidate_pr(
                            run,
                            pr=pr,
                            branch=branch,
                            extra_body=(
                                "Reconciled: this branch already carried this exact content from a prior "
                                "run that pushed but never opened a PR for it (for example a transient "
                                "`gh` failure). No new commit was made; this call only supplies the "
                                "missing PR.\n"
                            ),
                        )
                        return f"{_PREFIX} RECONCILED: opened the missing PR for already-pushed content: {create_output.strip()}"
                return f"{_PREFIX} NO-OP: observations produced no registry change; nothing proposed."

            if not plan.changed:
                # Preserve the same crash-recovery guarantee even when this run
                # captured only raw lifecycle evidence. A disposition delta is
                # intentionally not committed, but it must not suppress recovery
                # of a previously pushed canonical branch that still lacks a PR.
                if (
                    previous_sha is not None
                    and not historical_merged_tip
                    and not _is_ancestor(run, root, previous_sha, main_sha)
                    and _recoverable_candidate_delta(run, root, main_sha, previous_sha)
                ):
                    if _existing_open_pr_number(run, branch) is None:
                        create_output = _open_candidate_pr(
                            run,
                            pr=pr,
                            branch=branch,
                            extra_body=(
                                "Reconciled: this branch already carried canonical content from a prior "
                                "run that pushed but never opened a PR. Raw lifecycle evidence from this "
                                "run remains workflow-only; no new commit was made.\n"
                            ),
                        )
                        return f"{_PREFIX} RECONCILED: opened the missing PR for already-pushed content: {create_output.strip()}"
                return f"{_PREFIX} NO-OP: no canonical proposal; lifecycle evidence remains in the workflow artifact."

            if plan.changed:
                registry_path.write_bytes(plan.registry_bytes)
            if dispositions_changed:
                dispositions_path.write_bytes(captured_bytes)
            _run(run, ["git", "-C", str(worktree), "checkout", "-B", branch], what="create dedicated branch")
            _run(
                run,
                ["git", "-C", str(worktree), "add", "--", REGISTRY_RELATIVE_PATH, DISPOSITIONS_RELATIVE_PATH],
                what="stage knowledge candidate",
            )
            message = (
                f"chore(dpm): canonicalize {len(plan.integrated_proposal_ids)} proposal(s) from PR #{pr}\n\n"
                f"integrated_proposal_ids={list(plan.integrated_proposal_ids)}\n"
                f"skipped_items={plan.skipped_items}\n"
                f"captured_finding_ids={list(captured_ids)}\n"
                f"source_head={head}\n"
                "Generated by scripts/hunter_canonicalization_candidate_pr.py; carries "
                "materialize_learning_ledger's own atomic, replay-bound output unchanged."
            )
            canonical_name, canonical_email = _bound_writer_identity()
            _run(
                run,
                [
                    "env",
                    "-u",
                    "GIT_AUTHOR_NAME",
                    "-u",
                    "GIT_AUTHOR_EMAIL",
                    "-u",
                    "GIT_COMMITTER_NAME",
                    "-u",
                    "GIT_COMMITTER_EMAIL",
                    "-u",
                    "EMAIL",
                    "git",
                    "-C",
                    str(worktree),
                    "-c",
                    f"user.name={canonical_name}",
                    "-c",
                    f"user.email={canonical_email}",
                    "commit",
                    "-m",
                    message,
                ],
                what="commit registry candidate",
            )

            # The first commit fixes the reviewed content; the second binds its
            # request to that content without claiming external review authority.
            _write_governed_review_request(run, worktree, main_sha)
            _run(
                run,
                ["git", "-C", str(worktree), "add", "--", pre_ready.REVIEW_RELATIVE_PATH],
                what="stage governed review request",
            )
            _run(
                run,
                [
                    "env",
                    "-u",
                    "GIT_AUTHOR_NAME",
                    "-u",
                    "GIT_AUTHOR_EMAIL",
                    "-u",
                    "GIT_COMMITTER_NAME",
                    "-u",
                    "GIT_COMMITTER_EMAIL",
                    "-u",
                    "EMAIL",
                    "git",
                    "-C",
                    str(worktree),
                    "-c",
                    f"user.name={canonical_name}",
                    "-c",
                    f"user.email={canonical_email}",
                    "commit",
                    "-m",
                    "chore(review): bind canonicalization request to governing Issue",
                ],
                what="commit governed review request",
            )

            # A review request is committed *after* the reviewed content. Verify
            # the final commit's actual base-to-HEAD diff, not just its parent.
            # Otherwise a valid-looking request can be pushed with stale claims
            # and the trusted Reconcile fails only after PR creation.
            final_head = _run(
                run,
                ["git", "-C", str(worktree), "rev-parse", "HEAD"],
                what="resolve final candidate head",
            ).strip()
            final_document = json.loads((worktree / pre_ready.REVIEW_RELATIVE_PATH).read_text())
            final_changes = pre_ready.local_changes(main_sha, final_head, cwd=worktree)
            final_families, final_error = pre_ready.load_families(worktree / pre_ready.REGISTRY_RELATIVE_PATH)
            if final_error:
                raise CanonicalizationCandidatePrError(final_error)
            final_verdict = pre_ready.verify_review_request(
                final_document,
                base_sha=main_sha,
                changes=final_changes,
                families=final_families,
                issue_criteria=pre_ready.parse_issue_acceptance_criteria(
                    _run(
                        run,
                        ["gh", "issue", "view", GOVERNING_ISSUE, "--json", "body", "--jq", ".body"],
                        what="verify final governing Issue criteria",
                    )
                ),
                head_sha=final_head,
            )
            if not final_verdict.ok:
                raise CanonicalizationCandidatePrError(
                    "final committed review request does not match candidate HEAD: " + final_verdict.reason
                )

            new_tree = _run(
                run, ["git", "-C", str(worktree), "rev-parse", "HEAD^{tree}"], what="resolve candidate tree"
            ).strip()
            if previous_sha is not None and _remote_branch_tree(run, worktree, previous_sha) == new_tree:
                return (
                    f"{_PREFIX} NO-OP: dedicated branch already carries this exact canonicalization "
                    f"({previous_sha[:10]})."
                )

            # An empty expected value after the colon means "this ref must not
            # already exist on the remote" -- the correct lease for the very
            # first push of the dedicated branch, distinct from omitting a
            # value entirely (which git resolves from a local remote-tracking
            # ref that this disposable worktree never fetched and does not
            # have).
            _run(
                run,
                [
                    "git",
                    "-C",
                    str(worktree),
                    "push",
                    repo,
                    f"HEAD:refs/heads/{branch}",
                ],
                what="push dedicated branch",
            )

            existing = _existing_open_pr_number(run, branch)
            if existing is not None:
                return f"{_PREFIX} UPDATED: pushed new canonicalization content to existing PR #{existing}."

            create_output = _open_candidate_pr(
                run,
                pr=pr,
                branch=branch,
                extra_body=(
                    f"- integrated proposal ids: {list(plan.integrated_proposal_ids)}\n"
                    f"- skipped items: {plan.skipped_items}\n"
                ),
            )
            return f"{_PREFIX} OPENED: {create_output.strip()}"
        finally:
            shutil.rmtree(worktree, ignore_errors=True)
            _run(run, ["git", "-C", root, "worktree", "prune"], what="prune disposable worktree")


def _verify_writer_workspace(
    root: Path, plan: dict[str, Any], *, run: RunCommand, api: ApiBytes, signed_head: str | None = None
) -> str:
    """Use the existing owner-controlled TaskScope and persistent workspace rules."""
    from hunter_issue_agent_trigger import implementation_scope_from_issue_body
    from hunter_pre_push import _require_persistent_worktree

    from hunter.task_scope import path_matches_scope_entry

    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise CanonicalizationCandidatePrError("isolated Actions reader cannot prepare Writer content")
    try:
        _require_persistent_worktree(root)
        common = (
            root
            / _run(
                run,
                ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
                what="verify persistent Writer object database",
            ).strip()
        )
        _require_persistent_worktree(common)

        top = Path(
            _run(run, ["git", "-C", str(root), "rev-parse", "--show-toplevel"], what="verify Writer workspace").strip()
        ).resolve()
        branch = _run(run, ["git", "-C", str(root), "branch", "--show-current"], what="verify Writer branch").strip()
        head = _run(run, ["git", "-C", str(root), "rev-parse", "HEAD"], what="verify Writer head").strip()
        body = _object(api(f"repos/{_HANDOFF_REPOSITORY}/issues/{GOVERNING_ISSUE}"))
        if body.get("number") != int(GOVERNING_ISSUE) or "pull_request" in body:
            raise ValueError("not the governing Issue")
        scope = implementation_scope_from_issue_body(body["body"], task_id=f"issue-{GOVERNING_ISSUE}")
        paths = {REGISTRY_RELATIVE_PATH, DISPOSITIONS_RELATIVE_PATH, pre_ready.REVIEW_RELATIVE_PATH}
        if (
            top != root.resolve()
            or branch != plan["branch"]
            or head != (signed_head or plan["planning_base"])
            or scope.base_sha != plan["main"]
            or not fnmatch.fnmatchcase(branch, scope.branch_pattern)
            or any(
                not any(path_matches_scope_entry(p, a) for a in scope.allowed_paths)
                or any(path_matches_scope_entry(p, a) for a in scope.prohibited_paths)
                for p in paths
            )
        ):
            raise ValueError("exact Writer scope or workspace does not match planning base")
        status = _run(run, ["git", "-C", str(root), "status", "--porcelain=v1"], what="inspect Writer worktree")
        # A previous interrupted prepare may have touched only the two exact
        # materialized paths; byte comparison below rejects foreign content.
        if (signed_head is not None and status) or any(
            line[:2] != " M" or line[3:] not in {REGISTRY_RELATIVE_PATH, DISPOSITIONS_RELATIVE_PATH}
            for line in status.splitlines()
        ):
            raise ValueError("Writer workspace has unrelated or staged changes")
        return body["body"]
    except (ValueError, KeyError, TypeError, RuntimeError) as exc:
        raise CanonicalizationCandidatePrError(f"Writer scope/admission refused: {exc}") from exc


def _private_read(path: Path) -> bytes:
    """Local owner-only evidence, never bytes from a candidate symlink or shared file."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise CanonicalizationCandidatePrError("handoff intake file is outside the private Writer boundary")
        return stream.read()


def _verify_private_evidence_boundary(evidence: Path) -> None:
    """Use the existing private owner workspace, not a new signer or authority.

    The isolated Reader cannot access this boundary. Same-UID trusted Writer
    compromise is outside this guarantee; it is not a signed Knowledge Receipt.
    """
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise CanonicalizationCandidatePrError("isolated Actions reader cannot accept durable Writer intake")
    private_ancestor = False
    for directory in (evidence, *evidence.parents):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (os.geteuid(), 0):
            raise CanonicalizationCandidatePrError("handoff evidence ancestor is not owned by the Writer or system")
        if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise CanonicalizationCandidatePrError("handoff evidence ancestor is writable by another identity")
        if directory != evidence and info.st_uid == os.geteuid() and not info.st_mode & 0o077:
            private_ancestor = True
        if sys.platform == "darwin" and info.st_uid == os.geteuid():
            acl = subprocess.run(["/bin/ls", "-lde", str(directory)], check=True, capture_output=True, text=True).stdout
            if any(re.search(r"^\s*\d+:.*\ballow\b", line) for line in acl.splitlines()):
                raise CanonicalizationCandidatePrError("handoff evidence ACL grants non-private access")
    info = evidence.lstat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077 or not private_ancestor:
        raise CanonicalizationCandidatePrError("handoff evidence requires an owner-private persistent workspace")


@contextmanager
def _handoff_lock(root: Path, run: RunCommand) -> Iterator[Path]:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise CanonicalizationCandidatePrError("isolated Actions reader cannot accept durable Writer intake")
    common = (
        root
        / _run(
            run, ["git", "-C", str(root), "rev-parse", "--git-common-dir"], what="identify existing Git evidence store"
        ).strip()
    )
    from hunter_pre_push import _require_persistent_worktree

    common = common.resolve(strict=True)
    _require_persistent_worktree(common)
    evidence = common / "hunter-canonicalization-handoffs"
    evidence.mkdir(exist_ok=True, mode=0o700)
    if evidence.is_symlink() or evidence.resolve().parent != common:
        raise CanonicalizationCandidatePrError("handoff evidence store is not within Git authority")
    _verify_private_evidence_boundary(evidence)
    lock_path = evidence / "writer.lock"
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield evidence


def _consume_locked(
    artifact_id: int,
    *,
    evidence: Path,
    root: Path,
    repo: str,
    prepare: bool,
    api: ApiBytes,
    run: RunCommand,
    verified_knowledge_loader: Callable[[], KnowledgeView] | None = None,
    prepare_guard: Callable[[Path, dict[str, Any]], AbstractContextManager[None]] | None = None,
) -> dict[str, Any]:
    if type(artifact_id) is not int or artifact_id < 1:
        raise CanonicalizationCandidatePrError("invalid handoff artifact ID")
    path = evidence / f"{artifact_id}.zip"
    proof_path = evidence / f"{artifact_id}.intake.json"
    cached = _private_read(path) if path.exists() or path.is_symlink() else None
    preserved = proof_path.exists() or proof_path.is_symlink()
    if preserved:
        proof = _object(_private_read(proof_path))
        if (
            set(proof) != {"schema", "artifact_id", "metadata", "run", "writer"}
            or proof["schema"] != _INTAKE_SCHEMA
            or proof["artifact_id"] != artifact_id
            or proof["writer"] != "fafa33"
            or cached is None
            or not isinstance(proof["metadata"], dict)
            or not isinstance(proof["run"], dict)
        ):
            raise CanonicalizationCandidatePrError("preserved intake is incomplete or invalid")
        meta, source_run = proof["metadata"], proof["run"]
        manifest, observations, archive = _verify_handoff(artifact_id, meta, cached, source_run)
        _check_preserved_source(artifact_id, meta, source_run, archive, api=api)
    else:
        if _object(api("user")).get("login") != "fafa33":
            raise CanonicalizationCandidatePrError("durable intake requires the existing owner Writer identity")
        manifest, observations, archive, meta, source_run = _read_live_handoff(artifact_id, api=api, cached=cached)

    def accept_intake() -> None:
        # Source PR, producer and independent plan checks have succeeded.
        # Mark accepted LAST, after bytes and run lookup are durable.
        if not preserved and cached is None:
            _atomic_evidence_write(path, archive)
        index_path = evidence / f"run-{manifest['run_id']}.json"
        index_bytes = json.dumps({"artifact_id": artifact_id, "run_id": manifest["run_id"]}, sort_keys=True).encode()
        if index_path.exists() or index_path.is_symlink():
            if _private_read(index_path) != index_bytes:
                raise CanonicalizationCandidatePrError("preserved run index has a conflicting artifact")
        else:
            _atomic_evidence_write(index_path, index_bytes)
        if not preserved:
            proof = {
                "schema": _INTAKE_SCHEMA,
                "artifact_id": artifact_id,
                "metadata": meta,
                "run": source_run,
                "writer": "fafa33",
            }
            _atomic_evidence_write(proof_path, json.dumps(proof, sort_keys=True).encode())

    plan = manifest["plan"]
    result = json.loads(
        propose(
            pr=plan["source_pr"],
            head=plan["head"],
            base=plan["base"],
            observations=observations,
            repo=repo,
            repo_root=root,
            run=run,
            read_only=True,
            handoff=manifest,
            prepare=prepare,
            api=api,
            accept_intake=accept_intake,
            verified_knowledge_loader=verified_knowledge_loader,
            prepare_guard=prepare_guard,
        )
    )
    if result.get("action") == "ALREADY_REPRESENTED":
        current = result["plan"]
        _verify_exact_candidate_pr(run, current["existing_pr"], current["branch"], current["previous_sha"])
    result["artifact_id"] = artifact_id
    result["handoff_id"] = manifest["handoff_id"]
    result["archive_sha256"] = hashlib.sha256(archive).hexdigest()
    result["publication_authorized"] = False
    return result


def consume_handoff(
    artifact_id: int,
    *,
    root: Path,
    repo: str = "origin",
    prepare: bool = False,
    api: ApiBytes = _github_bytes,
    run: RunCommand = _default_run,
) -> dict[str, Any]:
    """Recoverable intake, actual every-time re-derivation; cached artifact is evidence only."""
    with _handoff_lock(root, run) as evidence:
        return _consume_locked(artifact_id, evidence=evidence, root=root, repo=repo, prepare=prepare, api=api, run=run)


def _verify_exact_candidate_pr(
    run: RunCommand,
    pr: int,
    branch: str,
    expected_head: str,
) -> None:
    report = _object(
        _run(
            run,
            [
                "gh",
                "pr",
                "view",
                str(pr),
                "--json",
                "state,headRefOid,headRefName,baseRefName,isCrossRepository,headRepositoryOwner",
            ],
            what="verify exact canonical candidate PR",
        ).encode()
    )
    owner = report.get("headRepositoryOwner")
    if (
        report.get("state") != "OPEN"
        or report.get("headRefOid") != expected_head
        or report.get("headRefName") != branch
        or report.get("baseRefName") != BASE_BRANCH
        or report.get("isCrossRepository") is not False
        or not isinstance(owner, dict)
        or owner.get("login") != "fafa33"
    ):
        raise CanonicalizationCandidatePrError("canonical candidate PR exact ref identity changed")


def _verify_live_writer_refs(
    run: RunCommand,
    root: Path,
    plan: dict[str, Any],
    *,
    expected_branch: str | None,
) -> None:
    branch = plan["branch"]
    result = _run(
        run,
        ["git", "-C", str(root), "ls-remote", "--heads", "origin", BASE_BRANCH, branch],
        what="recheck live Writer refs",
    )
    observed: dict[str, str] = {}
    for line in result.splitlines():
        bits = line.split()
        if len(bits) != 2 or not _sha40(bits[0]) or bits[1] in observed:
            raise CanonicalizationCandidatePrError("Writer ref evidence invalid")
        observed[bits[1]] = bits[0]
    target = {f"refs/heads/{BASE_BRANCH}": plan["main"]}
    if expected_branch is not None:
        target[f"refs/heads/{branch}"] = expected_branch
    if observed != target:
        raise CanonicalizationCandidatePrError("Writer refs changed; rederive before any publication")


def _verify_signed_writer(
    root: Path,
    plan: dict[str, Any],
    expected_head: str,
    *,
    orphan: bool,
    run: RunCommand,
    api: ApiBytes,
) -> None:
    body = _verify_writer_workspace(root, plan, run=run, api=api, signed_head=expected_head)
    _run(run, ["git", "-C", str(root), "verify-commit", expected_head], what="verify existing Writer signature")
    # Match the actual materialization, not merely a candidate's own receipt.
    if orphan and plan["previous_sha"] != expected_head:
        raise CanonicalizationCandidatePrError("orphan HEAD is not the approved exact ref")
    for rel, key in (
        (REGISTRY_RELATIVE_PATH, "registry_sha256" if orphan else "planned_registry_sha256"),
        (DISPOSITIONS_RELATIVE_PATH, "dispositions_sha256" if orphan else "planned_dispositions_sha256"),
    ):
        if hashlib.sha256((root / rel).read_bytes()).hexdigest() != plan[key]:
            raise CanonicalizationCandidatePrError("signed Writer content does not match independently rederived plan")
    changes = pre_ready.local_changes(plan["main"], expected_head, cwd=root)
    allowed = {REGISTRY_RELATIVE_PATH, DISPOSITIONS_RELATIVE_PATH, pre_ready.REVIEW_RELATIVE_PATH}
    if not changes or any(p not in allowed for change in changes for p in change.affected_paths()):
        raise CanonicalizationCandidatePrError("signed Writer candidate exceeds canonical knowledge paths")
    families, error = pre_ready.load_families(root / REGISTRY_RELATIVE_PATH)
    if error:
        raise CanonicalizationCandidatePrError(error)
    document = _object((root / pre_ready.REVIEW_RELATIVE_PATH).read_bytes())
    verdict = pre_ready.verify_review_request(
        document,
        base_sha=plan["main"],
        changes=changes,
        families=families,
        issue_criteria=pre_ready.parse_issue_acceptance_criteria(body),
        head_sha=expected_head,
    )
    if not verdict.ok:
        raise CanonicalizationCandidatePrError("signed Writer Finalizer is stale or incomplete: " + verdict.reason)
    if orphan:
        commit = _object(api(f"repos/{_HANDOFF_REPOSITORY}/commits/{expected_head}"))
        if (
            commit.get("sha") != expected_head
            or (commit.get("commit") or {}).get("verification", {}).get("verified") is not True
        ):
            raise CanonicalizationCandidatePrError("orphan remote signature is not verified by GitHub")


def complete_approved_handoff(
    artifact_id: int,
    *,
    root: Path,
    expected_head: str,
    run: RunCommand = _default_run,
    api: ApiBytes = _github_bytes,
) -> dict[str, Any]:
    """Existing Writer publication entry, only for separately approved signed HEAD.

    This call does not issue authorization. It is not invoked by the reader
    workflow. It reuses the canonical push guard and existing Draft creation.
    Remote refs/PR state, not a local success marker, determine restart behavior.
    """
    if os.environ.get("GITHUB_ACTIONS") == "true" or not _sha40(expected_head):
        raise CanonicalizationCandidatePrError(
            "owner-approved exact signed Writer HEAD required outside isolated Actions"
        )
    # Keep one local single-host Writer lock across intake, verification,
    # publication and Draft reconciliation; GitHub refs/fast-forward remain
    # authoritative for competing external writers.
    with _handoff_lock(root, run) as evidence:
        return _complete_locked(
            artifact_id, evidence=evidence, root=root, expected_head=expected_head, run=run, api=api
        )


def _complete_locked(
    artifact_id: int,
    *,
    evidence: Path,
    root: Path,
    expected_head: str,
    run: RunCommand,
    api: ApiBytes,
) -> dict[str, Any]:
    result = _consume_locked(artifact_id, evidence=evidence, root=root, repo="origin", prepare=False, api=api, run=run)
    action = result["action"]
    plan = result["plan"]
    branch = plan["branch"]
    if action == "ALREADY_REPRESENTED":
        if plan["previous_sha"] != expected_head or not plan["existing_pr"]:
            raise CanonicalizationCandidatePrError("represented candidate is not the approved exact HEAD")
        _verify_exact_candidate_pr(run, plan["existing_pr"], branch, expected_head)
        return {**result, "publication": "ALREADY_REPRESENTED", "pr_number": plan["existing_pr"]}
    if action == "CANONICALIZED":
        return {**result, "publication": "CANONICALIZED_NO_WRITE"}
    if action not in {"PREPARE_DELTA", "RECOVER_EXISTING_PR"}:
        raise CanonicalizationCandidatePrError("handoff is not an adjudicated publishable candidate")
    orphan = action == "RECOVER_EXISTING_PR"
    _verify_signed_writer(root, plan, expected_head, orphan=orphan, run=run, api=api)
    _verify_live_writer_refs(run, root, plan, expected_branch=plan["previous_sha"])
    if not orphan:
        # Never use the legacy temporary-worktree raw push. The already
        # reviewed exact local signed HEAD crosses the canonical launcher.
        _run(
            run,
            [sys.executable, str(root / "scripts/hunter_push.py"), "origin", f"HEAD:refs/heads/{branch}"],
            what="canonical Writer push",
        )
    _verify_live_writer_refs(run, root, plan, expected_branch=expected_head)
    existing = _existing_open_pr_number(run, branch)
    if existing is None:
        identity = _object(_run(run, ["gh", "api", "user"], what="verify existing Draft Writer identity").encode())
        if identity.get("login") != "fafa33":
            raise CanonicalizationCandidatePrError("Draft Writer identity is not the existing authorized owner")
        _open_candidate_pr(
            run,
            pr=plan["source_pr"],
            branch=branch,
            extra_body=f"- handoff artifact: {artifact_id}\n- exact signed candidate: {expected_head}\n",
        )
        existing = _existing_open_pr_number(run, branch)
    if existing is None:
        raise CanonicalizationCandidatePrError("published branch still lacks a verified Draft PR")
    _verify_exact_candidate_pr(run, existing, branch, expected_head)
    return {**result, "publication": "RECOVERED_DRAFT" if orphan else "PUBLISHED_DRAFT", "pr_number": existing}


def _owner_wake_api(endpoint: str) -> bytes:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "HUNTER_WORKSPACE_AUTHORITY_KEY_HEX",
            "HUNTER_WORKSPACE_WRITER_TOKEN",
            "HUNTER_WORKSPACE_READER_TOKEN",
            "HUNTER_WORKSPACE_LEASE_TOKEN",
        }
    }
    try:
        return subprocess.run(["gh", "api", endpoint], capture_output=True, check=True, env=env, timeout=30).stdout
    except subprocess.CalledProcessError as exc:
        if re.search(rb"\(HTTP (404|410)\)\s*$", (exc.stderr or b"").strip()):
            raise HandoffSourceUnavailable("official wake source is unavailable") from exc
        raise CanonicalizationCandidatePrError("authenticated wake retrieval failed") from exc


_KNOWLEDGE_PATH = ".github/workflows/hunter-issue-agent-knowledge.yml"
_KNOWLEDGE_WORKFLOW_ID = 375744405
WakeHint = tuple[int, int, int]


def _wake_run_identity(run: dict[str, Any], run_id: int) -> bool:
    return (
        run.get("id") == run_id
        and run.get("workflow_id") == _KNOWLEDGE_WORKFLOW_ID
        and run.get("path") == _KNOWLEDGE_PATH
        and run.get("event") == "workflow_run"
        and run.get("head_branch") == "main"
        and _sha40(run.get("head_sha"))
        and run.get("run_attempt") == 1
        and (run.get("repository") or {}).get("id") == _HANDOFF_REPO_ID
        and (run.get("head_repository") or {}).get("id") == _HANDOFF_REPO_ID
    )


def _wake_jobs(run_id: int, api: ApiBytes) -> list[dict[str, Any]]:
    jobs = _object(api(f"repos/{_HANDOFF_REPOSITORY}/actions/runs/{run_id}/attempts/1/jobs?per_page=100"))
    items = jobs.get("jobs")
    if (
        not isinstance(items, list)
        or jobs.get("total_count") != len(items)
        or not all(isinstance(j, dict) for j in items)
    ):
        raise CanonicalizationCandidatePrError("incomplete Knowledge job inventory")
    return items


def _wake_job_matches(jobs: list[dict[str, Any]], run_id: int, source_id: int) -> bool:
    def one(name: str) -> dict[str, Any]:
        matches = [j for j in jobs if j.get("name") == name]
        if len(matches) != 1 or matches[0].get("run_id") != run_id or matches[0].get("run_attempt") != 1:
            raise CanonicalizationCandidatePrError("Knowledge job source or attempt is not uniquely bound")
        return matches[0]

    ingest = one("knowledge-ingest")
    one(f"canonicalization-wake-{source_id}")
    return ingest.get("status") == "completed" and ingest.get("conclusion") == "success"


def verify_knowledge_wake(hint: WakeHint, *, api: ApiBytes = _owner_wake_api) -> str:
    source_id, run_id, attempt = hint
    if attempt != 1 or any(type(i) is not int or i <= 0 or i >= 10**18 for i in hint):
        raise CanonicalizationCandidatePrError("invalid native wake identity")
    run = _object(api(f"repos/{_HANDOFF_REPOSITORY}/actions/runs/{run_id}/attempts/1"))
    if not _wake_run_identity(run, run_id) or not _wake_job_matches(_wake_jobs(run_id, api), run_id, source_id):
        raise CanonicalizationCandidatePrError("Knowledge wake is not an authenticated successful ingest")
    # The notification job itself may still be running. Requiring the entire
    # run to finish would make its own notification impossible.
    return str(run["head_sha"])


def discover_knowledge_wakes(since: str, *, api: ApiBytes = _owner_wake_api) -> tuple[list[WakeHint], str]:
    """One bounded startup reconciliation, never invent a checkpoint or poll."""
    start = datetime.fromisoformat(since)
    if start.tzinfo is None or start > datetime.now(UTC):
        raise ValueError("invalid protected wake checkpoint")
    now = datetime.now(UTC)
    end = now - timedelta(minutes=2)
    query = urllib.parse.urlencode(
        {
            "branch": "main",
            "event": "workflow_run",
            "per_page": 50,
            "created": ">=" + start.astimezone(UTC).isoformat(timespec="seconds"),
        }
    )
    data = _object(api(f"repos/{_HANDOFF_REPOSITORY}/actions/workflows/{_KNOWLEDGE_WORKFLOW_ID}/runs?{query}"))
    runs = data.get("workflow_runs")
    if not isinstance(runs, list) or data.get("total_count") != len(runs) or len(runs) >= 50:
        raise CanonicalizationCandidatePrError("bounded startup Knowledge inventory incomplete")
    hints: list[WakeHint] = []
    incomplete = False
    for run in runs:
        if not isinstance(run, dict) or type(run.get("id")) is not int:
            raise CanonicalizationCandidatePrError("malformed Knowledge run inventory")
        run_id = run["id"]
        if not _wake_run_identity(run, run_id):
            raise CanonicalizationCandidatePrError("startup Knowledge run identity mismatch")
        if run.get("status") != "completed":
            incomplete = True
        jobs = _wake_jobs(run_id, api)
        matches = [
            m
            for j in jobs
            if isinstance(j.get("name"), str)
            and (m := re.fullmatch(r"canonicalization-wake-([1-9][0-9]{0,17})", j["name"])) is not None
        ]
        if len(matches) > 1:
            raise CanonicalizationCandidatePrError("ambiguous startup wake source")
        if matches:
            source_id = int(matches[0][1])
            if _wake_job_matches(jobs, run_id, source_id):
                hints.append((source_id, run_id, 1))
    # Never skip an in-flight run; overlap protects timestamp boundaries.
    return hints, since if incomplete or end <= start else end.isoformat(timespec="seconds")


def _owner_knowledge_view(root: Path) -> KnowledgeView:
    from hunter.automation import (
        issue_agent_control as control,
    )
    from hunter.automation import (
        issue_agent_knowledge as knowledge,
    )
    from hunter.automation import (
        issue_agent_state as state,
    )

    configuration = control.load_configuration(root)
    if configuration.repository != _HANDOFF_REPOSITORY or configuration.repository_id != _HANDOFF_REPO_ID:
        raise CanonicalizationCandidatePrError("owner Knowledge trust roots are not canonical")
    env = {k: v for k, v in os.environ.items() if k not in {"GH_TOKEN", "GITHUB_TOKEN"}}
    token = subprocess.run(
        ["gh", "auth", "token"], check=True, capture_output=True, text=True, env=env, timeout=15
    ).stdout.strip()
    if not token:
        raise CanonicalizationCandidatePrError("existing owner read identity unavailable")
    github = control.GitHubRest(configuration.repository, token)
    control.require_anchor(github, configuration, knowledge.KNOWLEDGE_LEDGER_REF)
    header = "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
    store = state.GitLedgerStore(f"https://github.com/{configuration.repository}.git", auth_header=header)
    _, view = knowledge.read(store, trust=configuration.trust, provenance=control.run_provenance(github, configuration))
    return view


@contextmanager
def _wake_prepare_guard(backend: WorkspaceSQLiteBackend, root: Path, plan: dict[str, Any]) -> Iterator[None]:
    # The existing private lease is not minted or renewed by a notification.
    token = os.environ.get("HUNTER_WORKSPACE_LEASE_TOKEN", "")
    checkpoint = os.environ.get("HUNTER_WORKSPACE_CHECKPOINT", "")
    with backend._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT body,seal FROM workspace_grants WHERE issue=?", (int(GOVERNING_ISSUE),)).fetchone()
        if row is None:
            raise WorkspaceAuthorityMismatch("canonicalization Writer grant unavailable")
        grant = backend._decode(*row)
        if (
            not token
            or not checkpoint
            or grant.repository != _HANDOFF_REPOSITORY
            or Path(grant.workspace).resolve() != root.resolve()
            or grant.branch != plan["branch"]
            or grant.head_sha != plan["planning_base"]
            or grant.base_sha != plan["main"]
            or grant.checkpoint != checkpoint
            or not hmac.compare_digest(grant.lease_token_digest, hashlib.sha256(token.encode()).hexdigest())
            or datetime.fromisoformat(grant.lease_expiry) <= datetime.now(UTC)
        ):
            raise WorkspaceAuthorityMismatch("canonicalization Writer lease or lineage unavailable")
        yield


def process_knowledge_wake(
    hint: WakeHint, *, root: Path, backend: WorkspaceSQLiteBackend, api: ApiBytes = _owner_wake_api
) -> str:
    """Owner-private entry point; no signing, publication or grant issuance."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise CanonicalizationCandidatePrError("hosted Reader cannot run the owner Writer")
    # Missing native source may recover only after the B1 accepted marker exists.
    try:
        knowledge_sha: str | None = verify_knowledge_wake(hint, api=api)
    except HandoffSourceUnavailable:
        knowledge_sha = None

    def run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("GIT_")
            and k
            not in {
                "GH_TOKEN",
                "GITHUB_TOKEN",
                "HUNTER_WORKSPACE_LEASE_TOKEN",
                "HUNTER_WORKSPACE_AUTHORITY_KEY_HEX",
                "HUNTER_WORKSPACE_READER_TOKEN",
                "HUNTER_WORKSPACE_WRITER_TOKEN",
            }
        }
        env["GIT_TERMINAL_PROMPT"] = "0"
        return subprocess.run(list(command), cwd=root, env=env, timeout=90, check=True, capture_output=True, text=True)

    if _object(api("user")).get("login") != "fafa33":
        raise CanonicalizationCandidatePrError("existing owner identity unavailable")
    origin = _run(
        run, ["git", "-C", str(root), "remote", "get-url", "origin"], what="authenticate owner repository"
    ).strip()
    if origin not in {
        f"https://github.com/{_HANDOFF_REPOSITORY}.git",
        f"https://github.com/{_HANDOFF_REPOSITORY}",
        f"git@github.com:{_HANDOFF_REPOSITORY}.git",
    }:
        raise CanonicalizationCandidatePrError("owner repository is not canonical")
    _run(run, ["git", "-C", str(root), "fetch", "origin", "main"], what="authenticate deployed owner source")
    main = _run(run, ["git", "-C", str(root), "rev-parse", "FETCH_HEAD"], what="resolve trusted main").strip()
    deployed = _run(run, ["git", "-C", str(root), "rev-parse", "HEAD"], what="resolve deployed owner code").strip()
    if not all(_sha40(sha) and _is_ancestor(run, str(root), sha, main) for sha in (deployed,) if sha is not None):
        raise CanonicalizationCandidatePrError("Knowledge job or owner source is not in trusted main")
    if knowledge_sha is not None and not _is_ancestor(run, str(root), knowledge_sha, main):
        raise CanonicalizationCandidatePrError("Knowledge job is not in trusted main")
    if _run(run, ["git", "-C", str(root), "status", "--porcelain"], what="authenticate deployed owner files"):
        raise CanonicalizationCandidatePrError("owner trusted source is not clean")
    view_cache: KnowledgeView | None = None

    def load_view() -> KnowledgeView:
        nonlocal view_cache
        if view_cache is None:
            view_cache = _owner_knowledge_view(root)
        return view_cache

    # The installed trusted root is the B1 evidence store. First validate and
    # durably accept Reader bytes, then read the anchored signed Knowledge view.
    with _handoff_lock(root, run) as evidence:
        if knowledge_sha is None:
            # Only the existing B1 verified intake marker permits source
            # expiration recovery. Never adopt from an unverified wake alone.
            index = _object(_private_read(evidence / f"run-{hint[0]}.json"))
            artifact = index.get("artifact_id")
            if type(artifact) is not int or index.get("run_id") != hint[0]:
                raise CanonicalizationCandidatePrError("missing accepted wake recovery source")
            _private_read(evidence / f"{artifact}.intake.json")
        artifact_id = handoff_artifact_for_run(hint[0], api=api, evidence=evidence)
        result = _consume_locked(
            artifact_id,
            evidence=evidence,
            root=root,
            repo="origin",
            prepare=False,
            api=api,
            run=run,
            verified_knowledge_loader=load_view,
        )
        action = result.get("action")
        if action in {"CANONICALIZED", "NO-OP", "ALREADY_REPRESENTED", "AWAITING_REVALIDATION"}:
            return str(action)
        pending = result["plan"]["state"]
        if pending not in _PENDING:
            raise CanonicalizationCandidatePrError("unknown wake continuation state")
        # A distinct approved persistent Writer workspace may prepare only the
        # exact content. If no live grant/lease exists, retain the accepted
        # source and report PENDING rather than create a workspace or task.
        if result.get("action") in {"PREPARE_DELTA", "AWAITING_ADJUDICATION"}:
            try:
                grant = backend.read_grant(int(GOVERNING_ISSUE))
            except WorkspaceAuthorityMismatch:
                return str(pending)
            writer_root = Path(grant.workspace)
            plan = result["plan"]
            if (
                grant.branch != plan["branch"]
                or grant.head_sha != plan["planning_base"]
                or grant.base_sha != plan["main"]
            ):
                return str(pending)
            prepared = _consume_locked(
                artifact_id,
                evidence=evidence,
                root=writer_root,
                repo="origin",
                prepare=True,
                api=api,
                run=run,
                verified_knowledge_loader=load_view,
                prepare_guard=lambda path, planned: _wake_prepare_guard(backend, path, planned),
            )
            if prepared.get("preparation") in {"PREPARED", "ALREADY_PREPARED"}:
                return "PREPARED" if pending == "PENDING_DELTA" else str(pending)
        # Orphan awaits the separate exact signed publication approval; a
        # prepared delta is not a canonicalized or adjudicated terminal result.
        return str(pending)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", type=int)
    parser.add_argument("--head")
    parser.add_argument("--base")
    parser.add_argument("--observations", type=Path)
    parser.add_argument("--repo", default="origin", help="Git read remote (default: origin)")
    parser.add_argument("--read-only", action="store_true", help="Inspect and plan without publication")
    parser.add_argument(
        "--handoff", action="store_true", help="Persist exact reader handoff next to lifecycle artifact"
    )
    parser.add_argument(
        "--consume-artifact", type=int, help="Receive one official canonicalization handoff in existing Writer"
    )
    parser.add_argument(
        "--prepare",
        action="store_true",
        help="Prepare exact content in authorized persistent Writer workspace; no push",
    )
    parser.add_argument(
        "--publish-approved-head", help="Existing authorized Writer only: complete an exact signed candidate"
    )
    parser.add_argument(
        "--consume-run", type=int, help="Receive the one official artifact of an existing completed run"
    )
    args = parser.parse_args(argv)

    if args.consume_artifact is not None or args.consume_run is not None:
        if args.consume_artifact is not None and args.consume_run is not None:
            parser.error("select an exact run or artifact, not both")
        if (
            args.read_only
            or args.handoff
            or any(v is not None for v in (args.pr, args.head, args.base, args.observations))
        ):
            parser.error("artifact intake cannot override source identity")
        try:
            root = Path.cwd()
            if args.repo != "origin":
                raise CanonicalizationCandidatePrError("Writer intake requires canonical origin")
            url = _run(_default_run, ["git", "remote", "get-url", "origin"], what="authenticate repository").strip()
            if url not in {
                f"https://github.com/{_HANDOFF_REPOSITORY}",
                f"https://github.com/{_HANDOFF_REPOSITORY}.git",
                f"git@github.com:{_HANDOFF_REPOSITORY}.git",
            }:
                raise CanonicalizationCandidatePrError("Writer repository is not canonical")
            if args.consume_artifact is not None:
                artifact_id = args.consume_artifact
            else:
                with _handoff_lock(root, _default_run) as evidence:
                    artifact_id = handoff_artifact_for_run(args.consume_run, evidence=evidence)
            if args.publish_approved_head:
                if args.prepare:
                    parser.error("prepare and approved publication must be separate")
                result = complete_approved_handoff(artifact_id, root=root, expected_head=args.publish_approved_head)
            else:
                result = consume_handoff(artifact_id, root=root, prepare=args.prepare)
        except (CanonicalizationCandidatePrError, OSError, ValueError) as exc:
            print(f"{_PREFIX} FAIL: {exc}")
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0
    if (
        args.prepare
        or args.publish_approved_head
        or not all(v is not None for v in (args.pr, args.head, args.base, args.observations))
    ):
        parser.error("reader requires source PR, exact head/base and observations")

    try:
        raw_bytes = args.observations.read_bytes()
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"{_PREFIX} FAIL: observations input is unreadable: {exc}")
        return 2
    if not isinstance(raw, list):
        print(f"{_PREFIX} FAIL: observations must be a JSON list")
        return 2

    try:
        if not args.read_only:
            raise CanonicalizationCandidatePrError(
                "automatic publication is suspended; use --read-only, then the existing authorized owner Workspace"
            )
        message = propose(pr=args.pr, head=args.head, base=args.base, observations=raw, repo=args.repo, read_only=True)
    except CanonicalizationCandidatePrError as exc:
        print(f"{_PREFIX} FAIL: {exc}")
        return 1

    plan = json.loads(message)
    if args.handoff:
        try:
            reader_sha = _run(_default_run, ["git", "rev-parse", "HEAD"], what="bind trusted reader").strip()
            manifest = make_handoff(
                plan,
                raw_bytes,
                repository=os.environ["GITHUB_REPOSITORY"],
                run_id=int(os.environ["GITHUB_RUN_ID"]),
                attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
                reader_sha=reader_sha,
                workflow_sha=os.environ["GITHUB_WORKFLOW_SHA"],
            )
            _atomic_evidence_write(Path.cwd() / _HANDOFF_MEMBER, json.dumps(manifest, sort_keys=True).encode())
        except (CanonicalizationCandidatePrError, KeyError, ValueError, OSError) as exc:
            print(f"{_PREFIX} FAIL: {exc}")
            return 1
    plan["raw_observations_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
    print(json.dumps(plan, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
