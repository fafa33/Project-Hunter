from __future__ import annotations

from typing import Any

import hunter_github_transport as transport
import hunter_governance_review_v2 as governance

CONVERT_TO_DRAFT_MUTATION = """
mutation ConvertPullRequestToDraft($pullRequestId: ID!) {
  convertPullRequestToDraft(input: {pullRequestId: $pullRequestId}) {
    pullRequest {
      id
      isDraft
    }
  }
}
"""


def convert_to_draft(token: str, pull_request_node_id: str) -> bool:
    if not pull_request_node_id:
        print("Warning: Pull request node id is unavailable; skipping best-effort Draft transition.")
        return False
    try:
        payload: dict[str, Any] = transport.request_graphql_json(
            url="https://api.github.com/graphql",
            headers={},
            query=CONVERT_TO_DRAFT_MUTATION,
            variables={"pullRequestId": pull_request_node_id},
            token=token,
            what="convert unadmitted pull request to draft",
        )
        converted = payload.get("convertPullRequestToDraft") or {}
        pull_request = converted.get("pullRequest") or {}
        if pull_request.get("isDraft") is not True:
            raise RuntimeError("GitHub did not confirm pull request draft state")
    except Exception as exc:
        print(f"Warning: GraphQL convertPullRequestToDraft failed ({exc}); continuing with admission failure.")
        return False
    return True


MARK_READY_MUTATION = """mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) { pullRequest { id isDraft } } }"""


def mark_ready(token: str, node_id: str) -> bool:
    try:
        payload = transport.request_graphql_json(
            url="https://api.github.com/graphql",
            headers={},
            query=MARK_READY_MUTATION,
            variables={"id": node_id},
            token=token,
            what="mark admitted PR ready",
            policy=transport.RetryPolicy(attempts=1),
        )
        pr = (payload.get("markPullRequestReadyForReview") or {}).get("pullRequest") or {}
        return pr.get("id") == node_id and pr.get("isDraft") is False
    except Exception as exc:
        print(f"Ready transition failed closed: {exc}")
        return False


def safe_draft(pr: dict, repository: str) -> bool:
    head, base = pr.get("head") or {}, pr.get("base") or {}
    return (
        isinstance(head, dict)
        and isinstance(base, dict)
        and isinstance(head.get("repo"), dict)
        and isinstance(base.get("repo"), dict)
        and head["repo"].get("full_name") == repository
        and base["repo"].get("full_name") == repository
        and base.get("ref") == "main"
        and bool(base.get("sha"))
        and pr.get("mergeable") is True
        and bool(pr.get("node_id"))
    )


def promote_verified_candidate(
    repository: str, token: str, pr_number: int, pr: dict[str, Any], mutation_token: str
) -> dict[str, Any] | None:
    """Perform only the existing Ready mutation after a trusted exact decision.

    The caller owns eligibility; this adapter independently rechecks the
    revision, node and state before mutation and confirms/rolls back afterwards.
    """
    if not mutation_token or pr.get("draft") is not True or not safe_draft(pr, repository):
        return None
    head_sha = (pr.get("head") or {}).get("sha")
    if not head_sha:
        return None
    latest = governance.read_mergeability(repository, token, pr_number)
    if (
        not safe_draft(latest, repository)
        or latest.get("state") != "open"
        or latest.get("draft") is not True
        or (latest.get("head") or {}).get("sha") != head_sha
        or (latest.get("base") or {}).get("sha") != (pr.get("base") or {}).get("sha")
        or latest.get("node_id") != pr.get("node_id")
    ):
        print(f"PR #{pr_number} stale before Ready transition")
        return None
    pull_request_node_id = str(latest.get("node_id") or "").strip()
    if not pull_request_node_id:
        print(f"PR #{pr_number} remains Draft: pull-request node id is unavailable")
        return None
    # The trusted admission controller owns only the Draft -> Ready transition.
    # Exact-head/base/fork and current security/evidence checks above are
    # mandatory; merge remains separately owner-authorized. Treat the mutation
    # response as advisory and confirm the resulting state through a fresh
    # primary-token read to handle ambiguous GraphQL outcomes without forging
    # readiness.
    mark_ready(mutation_token, pull_request_node_id)
    try:
        confirmed = governance.read_mergeability(repository, token, pr_number)
    except Exception as exc:
        # The Ready mutation may have succeeded even if the confirmation
        # read is unavailable. Restore Draft with the already-verified node
        # id so an API outage cannot leave an unconfirmed candidate Ready.
        rolled_back = convert_to_draft(mutation_token, pull_request_node_id)
        outcome = "restored Draft" if rolled_back else "Draft rollback was not confirmed"
        print(f"PR #{pr_number} Ready confirmation read failed " f"({type(exc).__name__}: {exc}); {outcome}.")
        return None
    if (
        confirmed.get("state") != "open"
        or confirmed.get("draft") is not False
        or (confirmed.get("head") or {}).get("sha") != head_sha
        or (confirmed.get("base") or {}).get("sha") != (pr.get("base") or {}).get("sha")
        or confirmed.get("node_id") != pr.get("node_id")
    ):
        # The privileged mutation may already have taken effect even though the
        # candidate changed before confirmation. Restore Draft on the still-open
        # PR so a HEAD/base/node race cannot leave an unadmitted candidate Ready.
        if confirmed.get("state") == "open" and confirmed.get("draft") is False:
            rollback_node_id = str(confirmed.get("node_id") or pull_request_node_id).strip()
            if not convert_to_draft(mutation_token, rollback_node_id):
                print(f"PR #{pr_number} Ready confirmation raced and Draft rollback was not confirmed")
            else:
                print(f"PR #{pr_number} Ready confirmation raced; restored Draft fail-closed")
        else:
            print(f"PR #{pr_number} Ready transition was not confirmed on the exact admitted candidate")
        return None
    print(f"PR #{pr_number} admitted and promoted Ready on exact head {head_sha}")
    return confirmed


def demote_unadmitted_candidate(
    repository: str,
    token: str,
    pr_number: int,
    pr: dict[str, Any],
    mutation_token: str,
    reason: str,
) -> bool:
    """A definitive code-admission refusal only: never mutate a stale PR."""
    head_sha = (pr.get("head") or {}).get("sha")
    if not mutation_token or not head_sha or pr.get("state") != "open":
        return False
    latest = governance.read_mergeability(repository, token, pr_number)
    if (
        latest.get("state") != "open"
        or (latest.get("head") or {}).get("sha") != head_sha
        or (latest.get("base") or {}).get("sha") != (pr.get("base") or {}).get("sha")
        or (latest.get("base") or {}).get("ref") != (pr.get("base") or {}).get("ref")
        or latest.get("node_id") != pr.get("node_id")
    ):
        print(f"PR #{pr_number} head changed while admission was evaluated; skipping stale Draft transition")
        return True
    if latest.get("draft") is True:
        print(f"PR #{pr_number} candidate admission is failure: {reason} (already Draft).")
        return False
    node = str(latest.get("node_id") or "").strip()
    if node and convert_to_draft(mutation_token, node):
        print(f"PR #{pr_number} returned to Draft because exact-head candidate admission is failure: {reason}")
    else:
        print(f"PR #{pr_number} candidate admission is failure: {reason} (Draft transition not confirmed).")
    return False
