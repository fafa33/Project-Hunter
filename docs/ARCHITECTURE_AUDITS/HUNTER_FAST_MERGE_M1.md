# Hunter Fast Merge — M1 decision-authority contract

Status: **proposed contract, not deployed**. Owner issue: #588; scoped delivery: #589. This document inventories the current authority boundaries and sets testable invariants. Do not remove required gates based on this document alone.

## Observed authorities (main at bd4cafb, 2026-10-09)

| Role | Current evidence / implementation | Authority boundary |
| --- | --- | --- |
| Current PR and review state | `scripts/hunter_merge_readiness_v2.py`: `ReadinessObservation`, live review-thread / CHANGES_REQUESTED and exact-head check readers; invoked by `scripts/hunter_governance_review/bootstrap_external_review_469.py::readiness_mode` | Reads live GitHub state; must bind to the exact PR head and current governance revision |
| Published merge readiness | `.github/workflows/hunter-merge-readiness.yml` → trusted default-branch checkout → `bootstrap_external_review_469.py readiness` → `hunter_merge_readiness_v2.main()` | Derived status only, not permission to merge; event, workflow-run, schedule and manual wakeups |
| Candidate admission | `scripts/hunter_governance_review_v2.py`, `read_trusted_upgrade_status` | Verified ingress signatures plus hosted exact-head proof while connector ingress is active; fail closed |
| Canonical preflight | `.github/workflows/hunter-pre-pr-preflight.yml` and trusted preflight-upgrade workflow | Expensive proof bound to immutable head, not a PR branch name |
| Independent reviewer | `.github/workflows/hunter-reviewer-collector.yml` is **workflow_dispatch-only**; trusted orchestration dispatches it. `.github/workflows/hunter-governance-reconcile.yml` wakes on `push` to main, `pull_request_target` (`ready_for_review`, `synchronize`), selected `workflow_run` completions, 5-minute cron and manual dispatch | Evidence and actionable findings, not an unbounded availability dependency; bot review-event approval holds were mitigated in #584 by removing direct review triggers |
| Final authorization | Repository owner | No automated merge without explicit approval |

## Active wakeup and status mapping (baseline; not a proposed implementation)

- **Merge Readiness wakeups:** `pull_request_target` (`opened`, `reopened`, `synchronize`, `ready_for_review`, `converted_to_draft`); `workflow_run` completion for CI, Dependency review, Governance Reconcile, Pre-PR Preflight, Trusted Preflight Upgrade and CodeQL bridge; offset 15-minute direct recovery in addition to the existing 5-minute Governance Reconcile handoff; `workflow_dispatch` with PR number. **Direct review-event triggers were removed in #584** to avoid approval-held bot runs; the cron is a recovery path, not a freshness guarantee.
- **Governance Reconcile wakeups:** main push, selected `workflow_run` completions (Pre-PR Preflight, Trusted Preflight Upgrade, Governance Review, Reviewer Collector), `pull_request_target` (`ready_for_review`, `synchronize`), 5-minute schedule and manual dispatch. It can dispatch privileged orchestration; reviewer collector itself has only `workflow_dispatch`.
- **Actual readiness status contract:** `hunter_merge_readiness_v2.Decision.state` is GitHub commit-status `success`, `failure` or `pending` in context `Hunter Merge Readiness`. `READY` maps to `success` only after exact-head safety prerequisites pass; `BLOCKED` maps to `failure` for verified safety defects; `WAITING` maps to `pending` for explicitly in-flight prerequisites and those transport/read exceptions that the active resolver treats as pending. For normal return paths, `hunter_governance_review_v2.candidate_admission` classifies malformed or absent admission evidence as `failure` (or an explicitly in-flight prerequisite as `pending`). **Current exception:** `hunter_merge_readiness_v2.candidate_admission_state` catches arbitrary exceptions from that call and returns `pending` with an evidence-unavailable diagnostic; this is fail-closed for READY but not a terminal `failure`. Do not treat the current exception mapping as a guaranteed bounded outage policy; changing it requires M2–M7 tests. Any alternative outage policy belongs to a separately tested M2–M7 change, not this baseline. `TIMED_OUT` is **not** a fourth GitHub status: a timed-out required safety proof must produce `failure` with a bounded diagnostic, while external reviewer `REVIEW_TIMED_OUT` is advisory and may still yield `success` when all deterministic safety checks pass. The owner merge guard revalidates live state; no published status alone grants owner authorization.
- **M5 migration caveat:** the baseline above documents the post-#584 `main` trigger contract at `bd4cafb`. Before implementing M5, re-read current `main` and write regression tests against its live triggers, not a historical pre-#584 snapshot.

## Confirmed current trust-boundary gap (M2/M4 hardening; not implemented by M1)

The live `.github/workflows/hunter-governance-review.yml` is triggered by `pull_request` and grants `statuses: write`. GitHub can evaluate a same-repository PR's candidate-authored workflow steps under that token, even when the Python bridge is checked out from the default branch. Consequently a candidate can add a status-publishing step and forge the protected `Hunter Merge Readiness` context. **The current deployment does not enforce invariant 3 below.** M2/M4 must eliminate candidate-reachable status-write permission (publish only from a default-branch trusted workflow), add an adversarial structural test of effective permissions across workflow/job declarations and all candidate-reachable trigger forms, and prove the malicious mutation fails before declaring the boundary enforced. Existing checkout-only tests are insufficient. This is a confirmed security gap, not evidence that PR #590 actually forged a status.

## Safety invariants (M2–M7 implementation contract)

1. **One authoritative final decision:** candidate proof and direct live governance evidence (review threads, CHANGES_REQUESTED, exact-head checks and trusted admission) are inputs; the legacy published `Hunter Governance Review` commit status is compatibility-only and is **not** a decision input or veto; one controller computes the READY / BLOCKED / WAITING policy and bounded timeout disposition for an exact PR number and immutable HEAD, projecting to the three GitHub states defined above. Other workflows may publish evidence, but must not independently grant READY.
2. **Live freshness:** before READY, re-fetch PR head, mergeability, current unresolved review threads, latest changes-requested reviews, relevant comments and exact-head checks. If the head or governance revision changes during evaluation, retry once against the new revision; if unstable, fail closed.
3. **Trust separation:** only default-branch trusted code may mint exact-head admission proof or final decision. Untrusted PR/review/comment payloads never execute privileged candidate code or directly publish READY. GitHub's approval-held bot events are not required gates.
4. **Bounded waiting:** every dependency has a named owner, deadline, terminal diagnostic and bounded retry. A missing external review response alone cannot block indefinitely; substantive safety findings must be resolved.
5. **No redundant full-suite rerun:** local fast targeted checks precede PR; one canonical hosted full proof per immutable head, with receipt reuse for unchanged validation definitions. **Exception:** if changed files intersect `PREFLIGHT_OWNED_PATHS`, `.github/workflows/hunter-trusted-preflight-upgrade.yml` must independently run its trusted full gate chain; candidate-authored proof cannot self-attest changed validation code or replace that trusted upgrade. Formatting, contract tests and changed-file review-target equality are enforced before publication.
6. **Owner-controlled merge:** READY is advisory to the owner, never authorization to merge. A later change invalidates READY and requires recomputation.
7. **Migration without bypass:** shadow old/new decisions on actual PRs and adversarial fixtures. Remove old gates only after measured parity and explicit owner cutover; retain fail-closed rollback.

## Adversarial acceptance matrix

| Case | Expected result |
| --- | --- |
| HEAD changes while checks are running | Old receipt invalid; no READY on new head |
| Human review dismissed or new changes-requested review | Live re-evaluation; no stale READY |
| Review thread becomes unresolved after last scheduled sweep | No READY until live state rechecked |
| Bot-authored review and inline comment | No manual approval-held required workflow |
| Hosted proof missing, stale, failed or wrong SHA | WAITING or BLOCKED, never READY |
| Collector retry stuck after success and bounded grace | Terminal timeout, no infinite pending |
| GitHub API unavailable or inconsistent during final read | Explicit WAITING/BLOCKED, never inferred success |
| Fork/untrusted review event | No privileged execution of candidate payload |
| Duplicate workflow reruns | Idempotent exact-head proof and status |
| Owner has not approved merge | Never merge |

## Delivery order and stop rule

M1 inventory/contract (#589) → M2 pre-push evidence gate → M3 trusted proof deduplication → M4 live decision authority → M5 event ingestion/wakeup → M6 bounded CI → M7 shadow rollout and cutover. Each milestone is an issue-bound, focused signed PR with its own verification and owner approval. **Do not add these changes to PR #584.** If a milestone exposes an unresolved safety dependency, stop and record its evidence rather than weakening an existing gate.

### #844 — OWNER-READY publisher contract (offline candidate)

The hosted Readiness status is preliminary evidence. Both operator `completion` and the final owner merge guard must use the same live policy, published required-check state and pinned publisher. CodeQL selects by exact PR HEAD, check name and configured App before selecting the latest result. A separate native CodeQL failure remains a veto. For Readiness only, GitHub enforces the required Actions App at protected merge. The owner guard requires active main rules without bypass actors, the pinned App, a unique current successful status at the repository and HEAD, an independent live evaluation and a final clean PR with unchanged HEAD and Base. This does not identify a specific workflow within the App. No custom publication receipt is required. Knowledge and Trusted Preflight retain independent provenance checks.

Deployment: validate and review offline, then use an existing, separately authorized Hunter publication scope and trusted release actor. Load the verifier and publisher from an independently trusted deployed default-branch revision, never from the PR under evaluation. Keep the existing ruleset, required contexts and Actions permissions. After the trusted release, reuse a valid current status without republishing it; verify the exact HEAD and use the same trusted owner guard before any SHA-bound merge. The live CodeQL and previous validation evidence do not need to be rerun just to fix publisher selection, subject to normal freshness and HEAD rules.

Bootstrap boundary: #848 is not the deployment vehicle for this repair and its existing Readiness run predates authenticated receipts. If the current canonical merge guard also rejects the existing approved delivery vehicle, the release is blocked until an existing owner-controlled trusted maintenance/admission path is independently verified and explicitly approved. Do not execute an unmerged guard as authority, invent an exemption, weaken branch protection, or create a new PR to conceal this dependency.

#### #844 cutover dependency and existing #847 vehicle

Read-only check: default branch `67ad7dacd3da7ede35948175b1c09232c0cf31b4` still deploys only the legacy Readiness status producer and owner guard. The protected final guard checks required App identity. Legacy status lacks authenticated App evidence; the native delegation described above is not deployed. A release must have proof from a controller that is already trusted before its merge; the release HEAD is never its own controller, even on synthetically consistent evidence. The connector governance-maintenance capability explicitly excludes trust roots and writes to main. The issuer/source-handling deployment workflows do not deploy the GitHub merge controller.

#847 remains the existing potential clone-capable publication vehicle, not independent activation authority. At `0f56ff3c4a3bf7a4644170de5ec946bdfb528c85` it was Draft with no successful exact-head required Trusted Preflight Upgrade and pending Readiness. The frozen #844 tree `a417a3a06748895e0a110db3a24d3e5964d1c6d1` has the same dependency-lock bytes as #848 but is not a clean fast-forward of #847. Three-way inspection identified seven textual overlaps requiring explicit reconciliation. Preserve #848's redacted provider diagnostics as well as exact-attempt proof, retry boundaries, lockfile, and test coverage; old PR-specific review-request bindings must never be copied to a new HEAD.

Owner decision required: admit a bounded **independent controller cutover** into the existing owner-controlled maintenance contract, only after it demonstrates an already trusted verifier can validate the signed release, exact tree, GitHub publisher provenance and every mandatory gate without invoking code from the candidate or relaxing the ruleset. Then the existing #847 branch can carry the reconciled scope, after official admission and separately approved publication and merge. If the architecture cannot satisfy that independent entry, both PRs remain blocked; no direct main write, candidate self-admission, new PR, or override is authorized. On deployed, authenticated controller evidence, only the missing #848 Readiness proof may be recovered on the unchanged exact HEAD; no scan or successful validation rerun is authorized. Evidence that expires remains a blocker.

Lineage reconciliation (follow-up): `0f56ff3c4a3bf7a4644170de5ec946bdfb528c85` is an actual ancestor of the local #844 integration lineage (the subsequent local test-harness commits are not release commits). The seven preliminary textual conflicts were obtained by treating the published main tip as the merge base of two independent branches. The published #847 head is the correct parent for a future, explicitly approved fast-forward update. An isolated index using that ancestry has no unmerged entries and produces the candidate tree exactly. This does not imply the old PR can merge or that its previous proof applies to the resulting HEAD.

Behavior audit of the seven apparent conflicts:

- Reconcile workflow: retain #847 exact-head scoping and quota stop. The approved bounded inventory and marker readers supersede unbounded CLI pagination; irrelevant review events do not wake optional CodeQL recovery.
- Defect Registry: retain every #847 family, preventive obligation and selector. Carry #848's restored publisher diagnostic obligation plus the cutover self-authentication regression.
- GitHub transport: retain #847 request attribution, credential/bucket isolation, cooldown and quota export. Respect both numeric and HTTP-date Retry-After values; defer when the delay exceeds policy rather than clipping it. Also retain #844 capacity reservation and scoped dispatch input validation.
- Transport tests: the old "ignore HTTP-date" and "cap provider wait" expectations are replaced by executable wait-or-defer assertions; no earlier retry is authorized.
- Governance tests: retain event-scoped processing; replace syntactic unbounded-pagination tests with bounded complete-inventory and no-partial-processing regressions.
- Resolution tests: retain exact marker/head rebind, duplicate prevention and failure behavior; test multi-page presence/absence, wrong markers, malformed and incomplete reads, and caps.
- Readiness refresh tests: retain legitimate exact-head wakeups, manual fallback and bounded recovery without reintroducing the redundant Knowledge Learning chain.

Preservation of #848: the lock file and the trusted-lane regression file are byte-identical to the reviewed PR. The combined publisher retains diagnostics without logging raw body/credentials and uses exact-attempt proof plus bounded ambiguous-publication recovery. Restored #848 diagnostic fixtures classify canonical installation exhaustion text in the absence of the quota header without treating it as a numeric capacity signal, and refuse contradictory positive remaining counts. Regenerate the candidate-scoped review request only in the official future publication lane. No synthetic integration commit or candidate proof can be used as publication or merge authority.
