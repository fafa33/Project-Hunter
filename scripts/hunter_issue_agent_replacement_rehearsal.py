"""Non-publishing rehearsal entrypoint for the Issue Agent replacement executor."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from hunter.auth.scoped_files import read_scoped_file
from hunter.automation.issue_agent_control import ControlRefused, load_configuration, trusted_execution_checkout
from hunter.automation.issue_agent_execution import (
    ISSUE_AGENT_VERIFYING_KEY_ENV,
    IssueAgentAuthorizationError,
    IssueAgentAuthorizationVerifier,
    SignedIssueAgentAuthorization,
    require_canonical_rehearsal_identity,
)
from hunter.automation.issue_agent_replacement_executor import (
    assert_rehearsal_has_no_publication_authority,
    validate_replacement_result,
)


def pinned_verifier(checkout: Path, environ: dict[str, str] | os._Environ[str]) -> IssueAgentAuthorizationVerifier:
    """The verifier for the repository-pinned K_AUTH public root.

    A separately configured verifying key is never a second authority: it must equal the pinned root, so a
    divergent or stale secret fails closed instead of silently moving the trust root.
    """

    return _verifier_for_root(load_configuration(checkout).authorization_verifying_key, environ)


def _verifier_for_root(pinned: str, environ: dict[str, str] | os._Environ[str]) -> IssueAgentAuthorizationVerifier:
    configured = environ.get(ISSUE_AGENT_VERIFYING_KEY_ENV, "").strip()
    if configured and configured != pinned:
        raise IssueAgentAuthorizationError("configured verifying key does not match the repository-pinned root")
    return IssueAgentAuthorizationVerifier.from_environment(environ={ISSUE_AGENT_VERIFYING_KEY_ENV: pinned})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--authorization", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--trust-roots-checkout", type=Path)
    args = parser.parse_args()
    assert_rehearsal_has_no_publication_authority(os.environ)
    try:
        root = trusted_execution_checkout(Path(__file__).resolve().parents[1], args.trust_roots_checkout)
        runner_temp = os.environ.get("RUNNER_TEMP")
        if not runner_temp or not Path(runner_temp).is_absolute() or not Path(runner_temp).is_dir():
            raise IssueAgentAuthorizationError("RUNNER_TEMP is required for rehearsal inputs")
        roots = (Path(runner_temp),)
        authorization = read_scoped_file(args.authorization, roots, limit=256 * 1024)
        result = read_scoped_file(args.result, roots, limit=8 * 1024 * 1024)
        configuration = load_configuration(root)
    except (OSError, ValueError, ControlRefused) as exc:
        raise IssueAgentAuthorizationError(str(exc)) from exc
    signed = SignedIssueAgentAuthorization.from_json(authorization)
    _verifier_for_root(configuration.authorization_verifying_key, os.environ).verify(signed)
    require_canonical_rehearsal_identity(signed, owner_login=configuration.owner_login)
    validate_replacement_result(result, signed_authorization=signed, rehearsal=True)
    print("replacement rehearsal validated; publication authority absent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
