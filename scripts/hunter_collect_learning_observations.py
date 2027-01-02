#!/usr/bin/env python3
"""Collect exact-head GitHub review observations without assigning defect authority."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import hunter_governance_review_v2 as governance

from hunter.automation.issue_agent_knowledge import receipt_schema_problems
from hunter.evidence_intelligence.knowledge_extraction_authority import (
    KnowledgeExtractionAuthority,
    KnowledgeExtractionError,
    structured_owner_disposition,
    validate_owner_adjudication,
)


def _normalized_login(value: str) -> str:
    login = value.strip().lower()
    return login[:-5] if login.endswith("[bot]") else login


def _trusted_reviewer_logins() -> frozenset[str]:
    import hunter_pre_ready_review as pre_ready

    pool, error = pre_ready.load_reviewer_pool()
    if pool is None or error:
        raise ValueError(f"reviewer pool unavailable: {error}")
    return frozenset(
        _normalized_login(str(agent.get("github_login") or ""))
        for agent in pre_ready.authority_pool_reviewers(pool)
        if str(agent.get("github_login") or "").strip()
    )


def _structured_owner_disposition(body: str) -> tuple[str, str, str, str | None, list[str]] | None:
    return structured_owner_disposition(body)


def _review_threads(repository: str, token: str, pr: int) -> dict[int, bool]:
    owner, name = repository.split("/", 1)
    query = """
    query($owner: String!, $name: String!, $number: Int!, $after: String) {
      repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
          reviewThreads(first: 100, after: $after) {
            nodes { isResolved comments(first: 1) { nodes { databaseId } } }
            pageInfo { hasNextPage endCursor }
          }
        }
      }
    }
    """
    result: dict[int, bool] = {}
    cursor: str | None = None
    while True:
        data = governance.transport.request_graphql_json(
            url="https://api.github.com/graphql",
            headers={},
            token=token,
            query=query,
            variables={"owner": owner, "name": name, "number": pr, "after": cursor},
            what="learning review threads",
        )
        page = data["repository"]["pullRequest"]["reviewThreads"]
        nodes = page.get("nodes")
        info = page.get("pageInfo")
        if not isinstance(nodes, list) or not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
            raise ValueError("review thread payload is malformed")
        for node in nodes:
            comments = (node.get("comments") or {}).get("nodes") if isinstance(node, dict) else None
            if (
                not isinstance(node, dict)
                or not isinstance(node.get("isResolved"), bool)
                or not isinstance(comments, list)
                or not comments
            ):
                raise ValueError("review thread evidence is malformed")
            comment_id = comments[0].get("databaseId") if isinstance(comments[0], dict) else None
            if not isinstance(comment_id, int):
                raise ValueError("review thread opening comment id is malformed")
            result[comment_id] = node["isResolved"]
        if not info["hasNextPage"]:
            return result
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise ValueError("review thread pagination cursor is malformed")


def _owner_replies(
    comments: list[dict[str, Any]], owner_login: str
) -> dict[int, tuple[str, str, str, str | None, list[str]]]:
    replies: dict[int, tuple[str, str, str, str | None, list[str]]] = {}
    for item in comments:
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        target = item.get("in_reply_to_id")
        if str(user.get("login") or "") != owner_login or not isinstance(target, int):
            continue
        parsed = _structured_owner_disposition(str(item.get("body") or ""))
        if parsed is not None:
            replies[target] = parsed
    return replies


def collect(
    repository: str,
    token: str,
    pr: int,
    head: str,
    base: str,
    *,
    thread_state: dict[int, bool] | None = None,
    preserve_owner_adjudication: bool = False,
    scoped_families: frozenset[str] | None = None,
    expected_owner_id: int | None = None,
) -> list[dict[str, Any]]:
    """Collect the durable review history for *pr*, including remediated older heads.

    A review comment is never promoted to confirmed knowledge merely because a
    bot wrote it or a thread was clicked Resolved.  Confirmation/exclusion is
    derived only from an explicit repository-owner disposition on that exact
    thread.  Resolution is additionally required for a confirmed finding, so a
    half-remediated thread cannot enter canonical learning.  Neutral findings
    remain durable observations instead of disappearing when HEAD moves.

    *thread_state*, when supplied, is used instead of a fresh fetch (ADR 0039 L11 hardening,
    Issue #586): a caller that already fetched this PR's live thread-resolution state for its own
    Knowledge Receipt obligation-fingerprint purposes reuses it here rather than a duplicate
    GraphQL request.
    """
    comments: list[dict[str, Any]] = []
    page = 1
    while True:
        payload = governance.request_json(repository, token, "GET", f"pulls/{pr}/comments?per_page=100&page={page}")
        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            raise ValueError("review comments payload must be a list of objects")
        comments.extend(payload)
        if len(payload) < 100:
            break
        page += 1

    owner = repository.split("/", 1)[0]
    # Only current REST replies may establish a new scoped receipt; a reconstructed
    # event or a deleted reply must not acquire authority through this profile.
    live_replies: dict[int, list[dict[str, Any]]] = {}
    if preserve_owner_adjudication:
        for comment in comments:
            user = comment.get("user")
            target = comment.get("in_reply_to_id")
            if (
                isinstance(user, dict)
                and user.get("login") == owner
                and (expected_owner_id is None or user.get("id") == expected_owner_id)
                and type(target) is int
                and _structured_owner_disposition(str(comment.get("body") or "")) is not None
            ):
                live_replies.setdefault(target, []).append(comment)

    # The webhook payload is immutable evidence for the event that woke this
    # collector. Current-state REST reconstruction alone is insufficient: a
    # trusted review comment may already have been deleted by the time a queued
    # job runs. Merge the authenticated event comment back into the scan before
    # disposition capture so created/deleted races cannot silently erase it.
    #
    # A deleted trusted-reviewer finding must be recovered this way (it is
    # never a reply, so it can only ever become a durable neutral observation
    # below -- never a disposition). A deleted OWNER *disposition reply*,
    # however, must never be revived as a live disposition: recovering it
    # into `comments` would let `_owner_replies()` parse a retracted
    # confirmation and, on an already-resolved thread, incorrectly promote a
    # finding to `confirmed`. The distinction uses the authenticated event's
    # own action plus the comment's author/reply-relationship identity, not
    # any inference from current REST state.
    event_path = os.environ.get("GITHUB_EVENT_PATH") or ""
    if event_path:
        try:
            with open(event_path, encoding="utf-8") as handle:
                event = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("GitHub event payload is unreadable") from exc
        event_repo = (event.get("repository") or {}).get("full_name") if isinstance(event, dict) else None
        event_pr = (event.get("pull_request") or {}).get("number") if isinstance(event, dict) else None
        event_action = event.get("action") if isinstance(event, dict) else None
        event_comment = event.get("comment") if isinstance(event, dict) else None
        if event_comment is not None and event_repo == repository and event_pr == pr:
            if not isinstance(event_comment, dict) or not isinstance(event_comment.get("id"), int):
                raise ValueError("GitHub review-comment event evidence is malformed")
            if not any(item.get("id") == event_comment["id"] for item in comments):
                event_user = event_comment.get("user") if isinstance(event_comment.get("user"), dict) else {}
                event_login = str(event_user.get("login") or "")
                is_deleted_owner_disposition_reply = (
                    event_action == "deleted"
                    and event_comment.get("in_reply_to_id") is not None
                    and event_login == owner
                )
                if not is_deleted_owner_disposition_reply:
                    comments.append(event_comment)

    trusted_reviewers = _trusted_reviewer_logins()  # top-level review authority only
    dispositions = _owner_replies(comments, owner)
    if thread_state is None:
        thread_state = _review_threads(repository, token, pr) if dispositions else {}
    observations: list[dict[str, Any]] = []
    for item in comments:
        if item.get("in_reply_to_id") is not None:
            continue
        comment_id = item.get("id")
        if not isinstance(comment_id, int):
            raise ValueError("review comment id must be an integer")
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        reviewer = str(user.get("login") or "")
        classification = None
        invariant = None
        fix_reference = None
        affected_paths: list[str] = []
        regression_evidence: list[str] = []
        claimed_family_id: str | None = None
        # ADR 0039 L11 (Issue #527): the fast-path Knowledge Receipt obligation and its
        # evidence. Deliberately independent of thread resolution: the mandated lifecycle is
        # "... -> regression test -> fast knowledge receipt -> focused verification -> resolve",
        # so a receipt must become eligible before the thread is ever resolved, not after.
        obligation = False
        receipt_eligible = False
        receipt_invariant = None
        receipt_fix_reference = None
        receipt_affected_path = None
        receipt_regression_evidence: list[str] = []
        receipt_family_id: str | None = None
        disposition = dispositions.get(comment_id)
        scope_proof = None
        use_scoped = False
        if disposition is not None:
            disposition_class, disposition_invariant, disposition_fix, disposition_family, disposition_tests = (
                disposition
            )
            use_scoped = preserve_owner_adjudication and (
                scoped_families is None or disposition_family in scoped_families
            )
            # A lifecycle disposition is terminal only when the exact thread is resolved.
            # Confirmed knowledge additionally requires the complete replayable evidence contract.
            if thread_state.get(comment_id) is True:
                obligation = disposition_class == "confirmed"
                if disposition_class != "confirmed":
                    classification = disposition_class
                elif (
                    disposition_fix
                    and disposition_family
                    and disposition_tests
                    and disposition_invariant
                    and item.get("path")
                ):
                    classification = "confirmed"
                    invariant = disposition_invariant
                    fix_reference = disposition_fix
                    affected_paths = [str(item["path"])]
                    regression_evidence = disposition_tests
                    claimed_family_id = disposition_family
            if use_scoped and disposition_class == "confirmed":
                replies = live_replies.get(comment_id, [])
                if len(replies) == 1:
                    reply = replies[0]
                    body = reply.get("body")
                    if isinstance(body, str):
                        proof = {
                            "schema_version": "hunter-owner-adjudication-v1",
                            "repository": repository,
                            "source_pr": pr,
                            "opening_comment_id": comment_id,
                            "reply_comment_id": reply.get("id"),
                            "owner_login": owner,
                            "owner_id": reply["user"].get("id"),
                            "reply_body": body,
                            "reply_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                            "reviewed_head_sha": head,
                            "reviewed_base_sha": base,
                            "source_event_head_sha": item.get("commit_id") or item.get("original_commit_id"),
                            "affected_path": item.get("path"),
                            "correction_commit": disposition_fix,
                            "regression_evidence": disposition_tests,
                            "family_id": disposition_family,
                            "invariant": disposition_invariant,
                        }
                        try:
                            scope_proof = validate_owner_adjudication(proof, repository=repository, owner_login=owner)
                        except KnowledgeExtractionError:
                            scope_proof = None
                if scope_proof is None:
                    # An incomplete/ambiguous new profile cannot fall back to v1.
                    classification = invariant = fix_reference = claimed_family_id = None
                    affected_paths = []
                    regression_evidence = []
            if (
                disposition_class == "confirmed"
                and (not use_scoped or scope_proof is not None)
                and disposition_fix
                and disposition_tests
                and disposition_invariant
                and item.get("path")
                # Receipt-eligible means the evidence actually satisfies the knowledge_receipt
                # schema, not merely that every field is non-empty (Issue #527, Copilot F2/F7):
                # split_owner_disposition accepts an abbreviated 7-39 character SHA, but the
                # schema requires a full SHA40, and a short invariant/malformed test id would
                # otherwise reach receipt_writes only to be rejected -- or worse, abort the batch.
                and not receipt_schema_problems(
                    correction_commit=disposition_fix,
                    invariant=disposition_invariant,
                    affected_path=str(item["path"]),
                    regression_evidence=disposition_tests,
                    v2=use_scoped,
                )
            ):
                receipt_eligible = True
                receipt_invariant = disposition_invariant
                receipt_fix_reference = disposition_fix
                receipt_affected_path = str(item["path"])
                receipt_regression_evidence = disposition_tests
                receipt_family_id = disposition_family
        # Do not let a live, authenticated but incomplete owner submission
        # disappear into the legacy/no-obligation green transport. This is
        # diagnostic input only; it creates no signed obligation or receipt.
        adoption_input_incomplete = (
            thread_state.get(comment_id) is False
            and disposition is not None
            and disposition[0] == "confirmed"
            # A schema-valid pending-adjudication receipt needs no family tag
            # (ADR 0039 L11). L7 manual resolution still requires matched-family.
            and (not receipt_eligible or receipt_fix_reference != head)
        )
        observations.append(
            {
                "source": "github-review",
                "provider": "github-review",
                "event_id": f"review-comment-{comment_id}",
                "source_pr": pr,
                "reviewed_head_sha": head,
                "reviewed_base_sha": base,
                "source_event_head_sha": item.get("commit_id") or item.get("original_commit_id"),
                "reviewer": reviewer or "github-review",
                "path": item.get("path"),
                "line": item.get("line") or item.get("original_line"),
                "message": str(item.get("body") or "review finding"),
                "availability": "available",
                "classification": classification,
                "invariant": invariant,
                "affected_paths": affected_paths,
                "fix_reference": fix_reference,
                "regression_evidence": regression_evidence,
                "claimed_family_id": claimed_family_id,
                "obligation": obligation,
                "receipt_eligible": receipt_eligible,
                "adoption_input_incomplete": adoption_input_incomplete,
                "receipt_invariant": receipt_invariant,
                "receipt_fix_reference": receipt_fix_reference,
                "receipt_affected_path": receipt_affected_path,
                "receipt_regression_evidence": receipt_regression_evidence,
                "receipt_family_id": receipt_family_id,
                **(
                    {"owner_adjudication": scope_proof if receipt_eligible else None}
                    if use_scoped and disposition is not None and disposition[0] == "confirmed"
                    else {}
                ),
            }
        )

    # Top-level reviews are durable evidence, but cannot become canonical
    # defect knowledge without a per-finding owner disposition.
    page = 1
    while True:
        payload = governance.request_json(repository, token, "GET", f"pulls/{pr}/reviews?per_page=100&page={page}")
        if not isinstance(payload, list):
            raise ValueError("reviews payload must be a list")
        for item in payload:
            if not isinstance(item, dict):
                raise ValueError("review must be an object")
            body = str(item.get("body") or "").strip()
            if not body:
                continue
            user = item.get("user") if isinstance(item.get("user"), dict) else {}
            reviewer = str(user.get("login") or "")
            if _normalized_login(reviewer) not in trusted_reviewers:
                continue
            observations.append(
                {
                    "source": "github-review",
                    "provider": "github-review",
                    "event_id": f"review-{item.get('id')}",
                    "source_pr": pr,
                    "reviewed_head_sha": head,
                    "reviewed_base_sha": base,
                    "source_event_head_sha": item.get("commit_id"),
                    "reviewer": reviewer or "github-review",
                    "path": None,
                    "line": None,
                    "message": body,
                    "availability": "available",
                    "classification": None,
                    "invariant": None,
                    "affected_paths": [],
                    "fix_reference": None,
                    "regression_evidence": [],
                    "claimed_family_id": None,
                }
            )
        if len(payload) < 100:
            break
        page += 1
    return observations


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--preserve-owner-adjudication", action="store_true")
    args = parser.parse_args()
    token = os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        raise SystemExit("GITHUB_TOKEN is required")
    # The inherited canonical Reader invokes the same CLI. Its profile is
    # selected from the exact workflow path, not a new Writer or credential.
    workflow_ref = os.environ.get("GITHUB_WORKFLOW_REF", "")
    canonical_reader = os.environ.get("GITHUB_ACTIONS") == "true" and workflow_ref.startswith(
        f"{args.repository}/.github/workflows/hunter-canonicalization-auto.yml@"
    )
    scoped = args.preserve_owner_adjudication or canonical_reader
    families = (
        KnowledgeExtractionAuthority(
            Path(__file__).resolve().parents[1] / "docs" / "DEFECT_REGISTRY.json"
        ).scoped_families()
        if scoped
        else None
    )
    print(
        json.dumps(
            collect(
                args.repository,
                token,
                args.pr,
                args.head,
                args.base,
                preserve_owner_adjudication=scoped,
                scoped_families=families,
            ),
            sort_keys=True,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
