# Issue Agent Execution Contract

> **Governing architecture (Issue #560, 2026-10-04).** [ADR 0037](ADR/0037-github-native-issue-agent-execution.md)
> and [ADR 0038](ADR/0038-source-handling-github-native-authority-store.md) are accepted and supersede every
> Railway-hosted part of this contract: the Railway runtime, issuer, ingress, provisioner, the SQLite execution
> ledger with its lease semantics, the status endpoint, and the I7 Railway observability. The durable authority is
> the signed, ruleset-anchored `hunter-state/**` ledger. The lifecycle is `AUTHORIZED -> RESULT_BOUND ->
> VALIDATED -> PUBLISHED -> COMPLETED | FAILED`, with COMPLETED only after an observed Draft PR. Execution,
> validation and publication are separated GitHub-hosted trust domains.
>
> Unchanged and reaffirmed: I1/I2 (target derived only from the signed authorization; immutable base), I5/I6
> (signed clone-capable candidate; GitHub opens the Draft PR after Pre-PR Preflight), I8 (a self-probe is never
> authority), and the TaskScope path authority.
>
> The sections below describe the Railway-era implementation. They remain as history until the ADR 0037
> slices replace the runtime, and they create no authority that conflicts with ADR 0037.

This document is the architecture and failure-state contract for the governed
Issue Agent path, from an owner-signed Issue authorization to a Draft pull
request that enters the existing Candidate Admission and governance chain. It
names one execution contract. Sections describing the current executable path are
implemented/proven only where stated; sections explicitly marked proposed, replacement,
or open evidence requirements are not implementation claims.

It adds no new authority. Candidate Admission, Hunter Governance Review,
Pre-Ready review, Merge Readiness and owner merge approval keep exactly their
existing definitions (`docs/HUNTER_GOVERNANCE_REVIEW.md`,
`docs/MERGE_READINESS_GATE.md`, `docs/CODE_WRITE_POLICY.json`). This contract
defines how a Railway execution produces a candidate those authorities can
evaluate.

## Direct Codex primary admission (2026-12-11)

[ADR 0041 F1 revision 6](ADR/0041-issue-agent-codex-governed-fallback.md) permits Codex directly in the existing
`run_executor` role for an `AUTHORIZED` attempt, through the attested `MacCodexIsolation` only. It retains the
attempt-1 sealed handoff, execution identity, signed ledger, SPM/DPM lineage, TaskScope collection and single
validation/publication path. A Kilo failure or fallback authorization is not required. Authentication, quota and
provider failures produce no sealed result and cannot chain to another executor.

The existing `execute` command now selects and attests the Mac port before reading X_EXEC, accepts no API-key
configuration for Codex and requires the pinned Mac workroot. This is repository support, not a live workflow cutover. The deployed workflow remains unchanged until
isolated authentication, protected-host approval and the [activation plan](superpowers/plans/2026-12-11-codex-primary.md)
are satisfied. F6 has not been relaxed. Personal CLI sign-in and mocked tests are not isolated persistent-auth
proof. Gateway drift remains an attestation refusal; the canonical provisioner's `--repair-gateway` mode repairs
only that file on an otherwise verified host, then re-verifies including live attestation. It requires root and
owner approval with the existing runner quiesced. It neither re-provisions users nor reinstalls the CLI.

## Why this contract exists

Before this contract, the Railway runtime advanced one static branch named by
the deployment variable `HUNTER_ISSUE_AGENT_EXECUTION_BRANCH`, cloned at
startup from that branch's own head. Three results followed from that:

- the signed implementation scope (`branch_pattern`, `base_ref`, `base_sha`)
  was carried to the prompt but never used by the runtime;
- the agent worked on whatever commit the shared branch happened to hold, not
  on the owner-pinned `base_sha`. In production the branch was 30 commits
  behind the pinned base of Issue #496;
- the shared branch name binds no Issue (`issue_for_branch` in
  `scripts/hunter_governance_review_v2.py`), and no step opened a pull
  request, so a successful execution could never become an admissible
  candidate.

## Target execution chain

```text
Issue authorization (owner-signed, exact implementation scope)
  -> execution target: exact base_sha + deterministic issue branch
  -> isolated per-authorization clone-capable workspace forked at base_sha
  -> governed agent provider
  -> targeted validation (exact head, fork point, linear history, preflight)
  -> guarded candidate push (create-only lease; signed, pre-push bound)
  -> Hunter / Pre-PR Preflight (existing, on push)
  -> Hunter / Issue Agent Candidate PR workflow -> Draft PR
  -> Candidate Admission / Hunter Governance Review (existing, clone-capable)
  -> Pre-Ready review (existing)
  -> Hunter Merge Readiness (existing)
  -> owner approval and merge (human; never automated)
```

Railway never opens the pull request. A GitHub workflow opens it after the
candidate branch is pushed. Connector admission is not used on this path; the
Issue Agent is an ordinary clone-capable writer.

## Invariants

### I1. The execution target is derived only from the signed authorization

`derive_execution_target` (`src/hunter/automation/issue_agent_workspace.py`)
is a pure function of the verified signed authorization:

| Field | Derivation | Refusal |
|---|---|---|
| `branch` | `issue-{issue_number}-{first 16 hex of the authorization identity digest}` | must match the signed `branch_pattern` and must bind the same Issue under the governance branch binding |
| `base_ref` | signed `implementation_scope.base_ref` | must be `main`, the only base the governance chain admits |
| `base_sha` | signed `implementation_scope.base_sha` | must be a full 40-character commit SHA |

It runs after the issuer signature is verified and **before** the ledger
claim. A document whose target cannot be derived is refused with HTTP 403
without consuming its authorization identity. Nothing in Issue text,
deployment configuration or provider output can choose or change the branch
or base. `HUNTER_ISSUE_AGENT_EXECUTION_BRANCH` is retired: it is ignored, and
startup logs a warning when it is still set.

### I2. The base is immutable per authorization

The workspace is forked at exactly `base_sha`. A changed base is a changed
authorization: the owner edits the Issue scope, which produces a new signed
authorization, a new authorization identity, and so a new branch. An existing
authorization branch is never rebased and `main` is never merged into it.
Targeted validation and the Draft PR workflow both refuse a candidate whose
history from `base_sha` to the head is not linear.

### I3. One isolated workspace per authorization

Each execution materializes a fresh workspace beneath the configured
workspace root (`HUNTER_ISSUE_AGENT_REPO_DIR`, which must lie under
`/app/.hunter-runtime-checkouts` on Railway). The workspace is named by the
authorization digest. Its `origin` is the canonical credential-free
`https://github.com/<owner>/<name>.git`. It fetches `main` and `base_sha`,
verifies that `base_sha` is a commit reachable from `main`, and checks out the
target branch at `base_sha`. The workspace is removed after the execution
reaches a terminal outcome. No workspace is shared between authorizations,
and none is prepared at startup.

### I4. The remote branch is created, never taken over

Before any provider runs, the remote target branch must be absent or already
point at `base_sha`. Any other remote head is a foreign write and fails the
execution closed. The trusted OpenCode publication pushes with a create-only
lease (`--force-with-lease=refs/heads/<branch>:`) when the branch is absent,
or with an exact-head lease otherwise. If validation fails after a push it
created, it deletes the branch it created; otherwise it restores the previous
head. Head advancement is measured against `base_sha` when the branch does not
exist yet.

### I5. The candidate is clone-capable and signed

Publication keeps the existing clone-capable discipline: a signed commit under
the authorization-bound writer identity, pushed through the repository
`.githooks/pre-push` boundary. Candidate Admission then requires a verified
signature from an authorized signer over the whole range, plus the trusted
hosted exact-head preflight proof. This contract changes neither requirement.

### I6. The Draft PR is opened by GitHub, conservatively

`.github/workflows/hunter-issue-agent-candidate-pr.yml` runs when
`Hunter / Pre-PR Preflight` completes successfully for a `push` whose head
repository is this repository.

`workflow_run` runs with this repository's permissions and secrets, so the job
never checks out, installs or executes candidate content. Its only checkout is
the workflow's own trusted default-branch commit (no ref is taken from event
data). Candidate identifiers reach the trusted script only as environment
values, and the dedicated token exists only in that one step.

The trusted default-branch decision module
(`scripts/hunter_issue_agent_candidate_pr.py`) opens a Draft PR only when all
of the following hold:

- the candidate head repository is this repository, never a fork;
- the head branch has the exact agent-branch shape
  `issue-<n>-<16 lowercase hex>` and binds Issue `<n>`;
- the workflow-run head SHA is still the branch head;
- Issue `<n>` exists and is an Issue, not a pull request;
- no pull request is open for that branch;
- the commit range from `main` is complete and non-empty, ends at the head,
  and contains no merge commit;
- every commit in that range carries a verified signature from an authorized
  signer in `docs/CODE_WRITE_POLICY.json`.

The PR is created with a dedicated token (`HUNTER_ISSUE_AGENT_PR_TOKEN`), not
the workflow `GITHUB_TOKEN`. GitHub does not start `pull_request` workflows for
events created by `GITHUB_TOKEN`, so a PR opened with it would never receive
`Quality Gates`, `dependency-review`, `CodeQL` or `Hunter Governance Review`.
When the secret is missing, the workflow fails closed with an explicit error
and opens nothing. The workflow never marks a PR ready, never approves and
never merges. A Draft PR creates no authority, so opening one grants the
candidate nothing that Candidate Admission has not independently verified.

### I7. Post-ACK outcomes are observable without Railway logs

The execution ledger records the execution target (`execution_branch`,
`base_sha`) at dispatch, and on success the provider and `head_after`. Every
terminal failure records a bounded `failure_code` from a fixed vocabulary,
alongside the existing `failure_type`. The issuer serves
`GET /issue-agent/status/<authorization_id>` through the public ingress. It
returns only non-secret fields:

- `state`, `claimed_at`, `dispatched_at`, `completed_at`, `failed_at`;
- `execution_branch`, `base_sha`, `head_after`, `provider`;
- `failure_type`, `failure_code`;
- `failure_attempts`, the per-provider attempt outcomes of an exhausted
  provider pool. These are runtime-owned fixed strings, never provider output.

It never returns the handoff document, the prompt or free-form failure text.
Malformed identities are refused by the ingress before anything is forwarded.

### I8. Readiness evidence must exercise the real execution boundary

The #519 startup self-check is **not** security authority for the production execution
path. Canary #520 disproved the earlier same-path claim: startup preserved
`RAILWAY_ENVIRONMENT` and selected the Railway permission shim, while the real
provider child environment stripped that marker and launcher selection fell through
to bubblewrap. Railway then refused namespace creation (`Operation not permitted`).
A probe executed through a different environment, launcher, workspace, credential
set, or privilege boundary cannot establish readiness for the real path.

Any future readiness contract must distinguish external enforcement from diagnostic
self-probes. A runner cannot establish its own trust merely by reporting that an
in-job probe passed. External platform controls establish the permitted runner class;
in-job probes may detect misconfiguration but are never the security authority.

The currently configured Railway permission shim is an OpenCode tool-permission
boundary, not OS/process/filesystem isolation, and MUST NOT be promoted as a secure
production execution backend merely to make a canary pass. Backend selection must be
explicit and fail closed; it must not be inferred from ambient deployment markers.

### I9. OpenCode runs in the directory it is given

OpenCode 1.18.30 resolves its project directory from the inherited `PWD`
variable, not from the process working directory. Before this contract, the
Railway sandbox shim launched OpenCode with the workspace as its working
directory but with the issuer's `PWD`, so every read and edit targeted the
issuer's directory instead of the isolated workspace. Every OpenCode process
now runs with `PWD` bound to its own working directory (`/workspace` inside
the bubblewrap sandbox), and `OLDPWD` removed.


## Post-#519 evidence and current execution status

The production canary evidence after #519 is intentionally preserved here so later
work does not rediscover the same boundary failures:

- Issue #520 reached signed provisioning and authorization successfully, then real
  execution selected `bwrap` and failed with namespace `Operation not permitted`; no
  candidate PR was created.
- The startup provider self-check and the real execution did not select the same
  launcher because their child environments differed. Therefore the previous I8
  same-launcher assertion was false.
- Inspection of the publication path found a separate security defect: candidate
  content can influence `.githooks/` / repository scripts that publication may execute
  while publication credentials are present. Candidate-controlled code must never
  execute in the credential-bearing publisher boundary.
- Targeted validation likewise must not execute candidate-controlled code on a
  secret-bearing orchestration host merely because that host is convenient.
- `allowed_paths` / `prohibited_paths` authority comes from the canonical Task Scope
  contract. A publisher must not invent a second protected-path authority.
- Repository visibility is public. Exact prompts, Evidence/Source Handling material,
  and candidate patch artifacts must therefore be classified for confidentiality
  before any design places them in Actions logs or publicly readable artifacts.
- Railway remains a candidate authority/ledger/ingress boundary. Moving execution to
  GitHub-hosted ephemeral jobs is a design direction under investigation, not yet an
  implemented or accepted runtime claim.
- Railway execution admission is mechanically retired: the issuer returns HTTP 503 before
  authorization claim/dispatch for the entire provider pool. No Issue carrying the live
  execution label is permitted until the replacement executor is rehearsed and separately
  authorized. This prohibition is path-wide, not specific to Issue #520. Old consumed/failed authorizations are never replayed. Issue #520 is
  only the canary to resume after the replacement path has rehearsal evidence.

### Proposed replacement-executor invariants (UNIMPLEMENTED)

1. Agent/model execution and publication authority are separate trust domains. The
   agent receives no repository write/signing credential; its output is untrusted data.
2. A publisher receives no model authority and executes no candidate-controlled code.
   It validates candidate data against the canonical Task Scope before publication.
3. Runner trust is established by external platform enforcement (for example an
   appropriately restricted ephemeral/JIT runner group). An in-job probe is diagnostic
   only and cannot self-attest runner trust.
4. Rehearsal must be structurally non-publishing: it receives no write credential and
   uses a distinct authorization/result class. A boolean flag beside a live write token
   is not sufficient isolation.
5. GitHub-hosted execution must treat the inter-job patch/artifact as hostile input.
   Exact validation rules will be derived from existing Task Scope authority rather
   than from a new hard-coded protected-path registry.

### Open questions required before a GitHub executor is implemented

These are evidence requirements, not decisions:

- Trace `authorize -> exact_prompt/handoff -> dispatch -> result -> ledger` and choose
  a result-return contract. GitHub OIDC push reporting and Railway pull observation
  must be compared against the existing ledger semantics.
- Determine the publication token/identity that both triggers downstream workflows and
  satisfies Candidate Admission writer provenance / verified-signature requirements.
- Determine which exact-prompt, Evidence, Source Handling, patch, log, and artifact
  fields may be exposed by a public repository's Actions surface.
- Trace the entire configured provider pool, not only OpenCode, before disabling the
  Railway executor. The unexplained visibility of the `bwrap` stderr line despite the
  expected `DEVNULL` provider stderr remains an open diagnostic question.

## Failure states

| # | State | Where detected | Outcome | Authorization consumed |
|---|---|---|---|---|
| F1 | issuer signature invalid / foreign repository / non-owner | `prepare_authorization` | 401/403 | no |
| F2 | scope has no `base_sha`, `base_ref != main`, or the derived branch does not match `branch_pattern` | `derive_execution_target`, before claim | 403 | no |
| F3 | authorization already claimed (replay, including A33/A34/A35) | ledger claim | 409 | already |
| F4 | Source Handling / pre-model rejection | before or after claim, as today | 422 | as today |
| F5 | `base_sha` not a commit reachable from `main` | workspace materialization | ledger `FAILED`, `failure_code=BASE_NOT_ON_MAIN` | yes |
| F6 | remote branch exists at a foreign head | workspace materialization | `FAILED`, `REMOTE_BRANCH_CONFLICT`; nothing pushed | yes |
| F7 | git transport failure while materializing | workspace materialization | `FAILED`, `WORKSPACE_UNAVAILABLE` | yes |
| F8 | every provider fails, is rate-limited, or does not advance the head | fallback dispatcher | `FAILED`, `PROVIDER_POOL_EXHAUSTED`, per-provider `failure_attempts` | yes |
| F9 | candidate not linear from `base_sha`, head mismatch, or preflight red | targeted validation | provider attempt failed; a branch the trusted publication created is deleted | yes |
| F10 | provider environment unsuitable | fallback dispatcher | `FAILED`, `ENVIRONMENT_UNSUITABLE` | yes |
| F11 | issuer restarted mid-execution (lease lapsed) | startup recovery | `FAILED`, `PROCESS_RESTART` | yes |
| F12 | pushed branch not agent-shaped, merge commit present, unsigned head, PR already open, Issue missing | Draft PR workflow | no PR; the workflow reports the refusal | n/a |
| F13 | `HUNTER_ISSUE_AGENT_PR_TOKEN` missing | Draft PR workflow | workflow fails closed; no PR | n/a |
| F14 | provider self-check fails: forbidden tool offered, shell executed, or probe cannot complete | Railway startup | no child starts; the service is not ready | n/a |

A consumed authorization is never retried. To try again, the owner creates a
new Issue event, which produces a new authorization, identity and branch.
Re-running an old GitHub event can only reproduce F3.

## Operator prerequisites

These are deployment facts that this repository cannot establish by itself:

1. **Repository secret `HUNTER_ISSUE_AGENT_PR_TOKEN`**: a fine-grained token
   of the repository owner with `pull_requests: write` and `contents: read` on
   this repository.
2. **Commit signing on Railway**: the publication signing key must be
   registered on the owner's GitHub account, so that GitHub reports the
   agent's commits as verified. Unverified commits fail Candidate Admission
   by design.
3. **`HUNTER_ISSUE_AGENT_REPO_DIR`** is now the workspace root, for example
   `/app/.hunter-runtime-checkouts/issue-agent`. Remove
   `HUNTER_ISSUE_AGENT_EXECUTION_BRANCH`; it is ignored.
4. **Provider**: at least one provider must pass the startup self-check.

## Proof

`tests/test_issue_agent_candidate_topology.py` proves the chain end to end
against a local bare Git repository standing in for GitHub:

- the real trigger signs the authorization;
- the real issuer edge admits it over HTTP;
- the real workspace runtime and fallback dispatcher materialize the
  workspace and run a deterministic stand-in provider;
- the real targeted validation checks the result;
- the real Draft PR decision module and governance branch binding evaluate the
  pushed candidate;
- the status endpoint reports the outcome.

The same file carries the negative cases for F2, F3, F5, F6 and F9, and for
F12 at the PR decision. The hosted pieces that a local test cannot exercise
are the GitHub workflow runtime, the token permissions and the real provider.
They are verified by the first authorized low-risk canary, not by Issue #496.
