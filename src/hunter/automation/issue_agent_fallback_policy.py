"""Fail-closed, single-attempt provider fallback admission for Issue #390 (ADR 0041 F2, Proposed).

This module does not launch an executor. The trusted lifecycle must prove
isolation and exclusive workspace ownership before using this decision.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass

# A generic nonzero exit or timeout is not evidence of provider rate limiting:
# it could conceal a security or sandbox failure. MODEL_NOT_FOUND is a primary
# configuration defect, so falling back would hide it.
RECOVERABLE_PROVIDER_FAILURES = frozenset({"RATE_LIMIT", "QUOTA_EXCEEDED", "NETWORK"})


# The current GitHub Issue-agent route can only set up the Kilo adapter.
# No signed provider-neutral hosted route is inferred from old dispatches.
_HOSTED_ISSUE_PRIMARY_EXECUTOR = "kilo"
_HOSTED_ISSUE_FALLBACK_EXECUTOR = "codex"


# This trusted deny rule is independent of historical workflow arguments, provider
# availability and operator environment. A governed owner decision must amend
# the policy before a retired provider can be used again.
_RETIRED_EXECUTOR_IDENTITIES = frozenset({"kilo", "kilocode", "@kilocode/cli"})


def executor_is_permitted(provider: str) -> bool:
    """Return whether the requested identity passes the retirement check only."""
    identity = provider.strip().casefold()
    return bool(identity) and identity not in _RETIRED_EXECUTOR_IDENTITIES


@dataclass(frozen=True)
class FallbackEvidence:
    primary: str
    secondary: str
    # Untrusted hint: classified from stderr of a model-influenced process.
    stderr_category: str
    # Trusted: a model-free provider probe run by the executor's trusted step.
    probe_category: str
    primary_result_artifacts: int
    authorization_valid: bool
    proof_published: bool
    isolation_verified: bool
    workspace_exclusive: bool
    attempts_started: int


def permit_codex_fallback(evidence: FallbackEvidence) -> bool:
    """Allow one sequential fallback only with independently verified gates.

    No model text, Issue instructions, or generic executor advisory can grant
    authority: the untrusted stderr hint must agree with the trusted probe.
    Caller must independently validate every boolean against trusted signed
    state and isolation attestations.
    """
    return (
        evidence.primary == "kilo"
        and evidence.secondary == _HOSTED_ISSUE_FALLBACK_EXECUTOR
        and executor_is_permitted(evidence.secondary)
        and evidence.probe_category in RECOVERABLE_PROVIDER_FAILURES
        and evidence.stderr_category == evidence.probe_category
        and evidence.primary_result_artifacts == 0
        and evidence.authorization_valid
        and not evidence.proof_published
        and evidence.isolation_verified
        and evidence.workspace_exclusive
        and evidence.attempts_started == 1
    )


def hosted_issue_primary_is_permitted() -> bool:
    """Decide whether the existing hosted adapter may start or receive a Grant."""
    return executor_is_permitted(_HOSTED_ISSUE_PRIMARY_EXECUTOR)


def _main() -> int:
    parser = argparse.ArgumentParser(description="Check the trusted Issue-agent executor retirement policy")
    route = parser.add_mutually_exclusive_group(required=True)
    route.add_argument("--hosted-primary", action="store_true")
    route.add_argument("--codex-fallback", action="store_true")
    args = parser.parse_args()
    allowed = (
        hosted_issue_primary_is_permitted()
        if args.hosted_primary
        else executor_is_permitted(_HOSTED_ISSUE_FALLBACK_EXECUTOR)
    )
    if not allowed:
        print("EXECUTOR_RETIRED: the configured executor was retired by the owner")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
