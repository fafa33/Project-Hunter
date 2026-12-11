# Direct Codex primary execution implementation plan

Owner mission: replace Kilo using the existing ChatGPT Plus entitlement, through ADR 0041's existing isolation
and canonical Issue Agent lifecycle. No API dependency, credential copying, second executor lane or automatic merge.
Governing lineage: Issue #390; current owner instruction supersedes its earlier fallback-only direction.

## Repository checkpoint (no host activation)

- [x] Prove direct attempt-1 Codex execution with the real signed-ledger/transport fixtures; reject other isolation
  ports, wrong-run attempts, cross-attempt seals, credential leaks and failed authentication/quota outcomes.
- [x] Permit that execution only through the existing attested Mac port. Preserve SPM/DPM, transport bindings,
  collector, validator, publisher, and signed result identity. Do not select providers from Issue text.
- [x] Add a gateway-only repair mode to the existing provisioner: committed checkout, root, all other host checks
  passing, locked existing target, no user/binary/profile/plist/credential changes, verification afterwards.
- [x] Record defect prevention and the ADR F1 amendment. F6 remains unchanged until live proof exists.
- [ ] Run focused regression/lint/type gates, Writer Finalizer, signed commit and hunter_push.py; verify remote HEAD.

## Protected-host activation plan (requires owner approval)

Current baseline: main 7f6fedab4e6c81a932e4802a940d32c6e7b49495, 16/17 host checks pass.
Only /Library/Hunter/model_egress_gateway.py differs.
Installed SHA-256: `3eac5e70e407b1f62894b02f79b7f793688f50fdc7959e21fda11bfe7bacb457`.
Canonical source SHA-256: `888ae25525c7706c7b5b536908ff1a74ed1104d16a0593407e5a80dff3818c7b`. The pinned 0.167.0 binary, launcher, sandbox, principals,
workroot ACLs, socket and launchd definition already match. Preserve all of them.

1. Quiesce the existing self-hosted execution runner; no in-flight model run or pending host preparation.
2. From the reviewed signed checkpoint, approve gateway-only repair using
   `sudo python3 scripts/issue_agent/provision_codex_fallback_host.py --repair-gateway --checkout <checkpoint>`.
   The command must refuse any other drift and verifies after the one-file repair. No tarball or account recreation.
3. Run security attestation as hunterrunner through the existing launcher. A failure keeps execution disabled.
4. Establish a fresh ChatGPT session under hunteragent, using only the dedicated CLI and local gateway. Any device
   sign-in is performed once by the owner; never read/copy personal credentials or emit session tokens.
5. Before proposing F6 persistence, demonstrate a second process can authenticate non-interactively, refresh/restart
   behavior, private permissions and denial of model access to a persistent credential. Existing per-run same-uid
   token exposure is not evidence that long-lived credential exposure is safe. If the current launcher cannot
   enforce that separation, stop and present the smallest substantiated F6 change for owner approval.
6. Only with that proof amend F6 and activate the Mac port in the existing execute workflow (the execute command
   already reuses that port), retaining
   workspace grant admission, exclusive concurrency, attempt-1 X_EXEC transport and canonical result binding.
   Environment-key migration to the Mac must be approved and must not colocate X_EXEC with X_FB.
7. Run one bounded owner-authorized canary through the signed SPM/DPM lifecycle, with exact-head validation,
   signed provenance, Draft publication and canonical hosted proof. Record observed model only from CLI evidence.

The repository command attests the Mac before reading X_EXEC and refuses any API-key configuration for Codex.
The role tests use signed ledgers and sealed transport with a simulated launcher; they do not prove live host execution.

No live authentication, persistent-auth safety, primary workflow activation, hosted canary or E2E success is claimed
by the repository checkpoint. No Governance/Preflight/#587 worktree or PR is part of this scope.

## Checkpoint verification

- Initial focused RED: 12 expected failures (direct role admission and missing gateway repair).
- Initial CLI RED: 3 expected failures (primary Codex wrongly requested an API key).
- Initial broader focused run: 235 passed; one structural installer-target assertion failed due to AST traversal
  ordering, corrected to compare the same exact target set independently of traversal order.
- Subsequent CLI/provisioner/workflow contracts: 234 passed, including the corrected installer-target assertion.
- Ruff, Black check, and targeted Mypy (three production files) pass. Defect Prevention Guard passes.
- DFF-126 and DFF-127 record host-drift and subscription-executor prevention. No knowledge-ledger signature,
  receipt, independent review, hosted Pre-PR result or live canary has been fabricated.
- Live host remains 16/17; sudo reports a password is required. F6 and host files remain unchanged.
