# Architecture Decision Records

## Purpose

This directory contains Project Hunter's Architecture Decision Records (ADRs).

ADRs record durable architectural decisions that require explicit context, consequences, alternatives, and lifecycle history.

They do not replace the Constitution, Principles, canonical architecture documents, development governance, implementation contract, or sprint specifications.

## Authority

ADRs are subordinate to:

- `docs/PROJECT_CONSTITUTION.md`;
- `docs/PROJECT_PRINCIPLES.md`; and
- all higher-authority documents identified by `docs/CANONICAL_ARCHITECTURE_MAP.md`.

The canonical document-authority hierarchy is owned and defined only by `docs/CANONICAL_ARCHITECTURE_MAP.md`.

Accepted ADRs are binding architectural decisions within that hierarchy until explicitly superseded or deprecated by a later accepted ADR.

An ADR may clarify or extend an earlier decision without superseding it. Supersession must be explicit.

## Required Structure

Every ADR must include:

- `Status`;
- `Context`;
- `Decision`;
- `Consequences`;
- `Alternatives Considered`.

An ADR may include additional sections such as `Reasoning`, `Implementation Status`, `Compatibility`, `Non-Goals`, or migration requirements when they improve auditability.

## Status Values

- `Proposed` — under discussion and not binding.
- `Accepted` — binding architectural decision.
- `Superseded` — explicitly replaced by a later accepted ADR.
- `Deprecated` — historically relevant but no longer preferred for new work.

Accepted architecture does not automatically imply completed implementation. ADR 0028 is an accepted architecture contribution only; its production implementation remains incomplete.

Where implementation status matters, the ADR must state it explicitly and must not represent unimplemented capabilities as complete.

## Amending an ADR

A later accepted ADR may amend a specific part of an existing ADR without replacing the entire decision.

The amendment must:

- identify the affected ADR and section;
- state the exact change;
- preserve unaffected decisions;
- describe compatibility, migration, and implementation consequences where applicable.

## Extending an ADR

A later ADR may extend an earlier decision by adding detail, authority boundaries, or implementation gates without changing the earlier decision.

An extension must state that the earlier ADR is reaffirmed and not superseded.

## Superseding an ADR

Supersession requires a later accepted ADR that explicitly:

- names the superseded ADR;
- defines the replacement decision;
- identifies migration, cutover, rollback, and compatibility effects where applicable;
- updates this index.

A code change, repository structure, persisted record, test, sprint document, or implementation report cannot supersede an ADR implicitly.

## Deprecating an ADR

Deprecation preserves historical context while declaring that the decision should not govern new work.

The deprecating ADR or governed documentation change must state the replacement guidance and update this index.

## Runtime and Implementation Changes

Runtime behavior must not be changed merely by editing an ADR.

Implementation, tests, migrations, configuration, reports, and dependent canonical documents must be updated through the normal development lifecycle.

Persistence, automation, presentation, or code existence does not establish architectural authority unless an accepted ADR grants it.

## Consistency Requirements

Every accepted ADR must remain consistent with:

- the Constitution;
- Project Principles;
- the Canonical Architecture Map;
- applicable architecture and runtime documents;
- previously accepted ADRs unless an explicit amendment or supersession is declared;
- Development Governance;
- the Implementation Contract.

Conflicts must be resolved before implementation proceeds.

## Index

| ADR | Title | Status | Primary Scope |
| --- | --- | --- | --- |
| [0001](0001-discovery-first.md) | Discovery-First Architecture | Accepted | Market-wide discovery before deep analysis |
| [0002](0002-evidence-first.md) | Evidence-First Outputs | Accepted | Provenance, traceability, missing evidence, replay safety |
| [0003](0003-candidate-registry.md) | Dynamic Candidate Registry | Accepted | SQL-backed market registry and lifecycle control |
| [0004](0004-trust-layer.md) | Trust Layer Before Intelligence | Accepted | Identity confidence, source reliability, conflicts, unavailable states |
| [0005](0005-entity-model.md) | Entity Model Separation | Accepted | Economic entities, representations, contracts, listings |
| [0006](0006-knowledge-graph.md) | Future Knowledge Graph | Accepted | Relationship modeling after identity and evidence foundations |
| [0007](0007-canonical-runtime-option-a.md) | Canonical Runtime Option A | Accepted | Current production analytical runtime classification |
| [0008](0008-plugin-sdk-architecture.md) | Plugin SDK Architecture | Accepted | Versioned extension boundary for plugins and external integrations |
| [0009](0009-repository-purification.md) | Repository Purification | Accepted | Provider, service, repository, and persistence authority boundaries |
| [0010](0010-intelligence-engine-foundation.md) | Intelligence Engine Foundation | Accepted | Service-owned intelligence engine execution over persisted evidence |
| [0011](0011-developer-intelligence-engine.md) | Developer Intelligence Engine | Accepted | Deterministic developer findings over persisted developer evidence |
| [0012](0012-tokenomics-intelligence-engine.md) | Tokenomics Intelligence Engine | Accepted | Deterministic tokenomics findings over persisted tokenomics evidence |
| [0013](0013-governance-intelligence-engine.md) | Governance Intelligence Engine | Accepted | Deterministic governance findings over persisted governance evidence |
| [0014](0014-security-intelligence-engine.md) | Security Intelligence Engine | Accepted | Deterministic security findings over persisted security evidence |
| [0015](0015-onchain-intelligence-engine.md) | On-chain Intelligence Engine | Accepted | Deterministic on-chain findings over persisted on-chain evidence |
| [0016](0016-runtime-analytical-authority.md) | Runtime Analytical Authority | Accepted | Canonical runtime, semantic owners, and experimental-output promotion rules |
| [0017](0017-experimental-opportunity-pipeline.md) | Experimental Opportunity Pipeline | Accepted | Controlled research/replay authorization without production promotion |
| [0018](0018-experimental-opportunity-factor-sourcing.md) | Experimental Opportunity Factor Sourcing | Accepted | Factor-by-factor persisted-source eligibility and anti-double-counting gate |
| [0019](0019-prediction-evaluation-authority.md) | Prediction Evaluation Authority | Accepted | Canonical evaluation lifecycle, correctness, accuracy, and calibration authority |
| [0020](0020-canonical-market-validation-input-authority.md) | Canonical Market Validation Input Authority and Strict-Known Replay | Accepted | Input ownership, missingness, anti-aliasing, and cutoff-safe replay |
| [0021](0021-canonical-valuation-evidence-authority.md) | Canonical Valuation Evidence Authority | Accepted | Valuation-family evidence and service-authority contracts |
| [0022](0022-canonical-valuation-methodology.md) | Canonical Valuation Methodology | Accepted | First-entity-class fair-value model, permitted/prohibited methodologies, calibration and audit gate |
| [0023](0023-supply-basis-coherence-tolerance.md) | Supply Basis Provider-Data Coherence Tolerance | Accepted | Amends ADR 0022 Scope criterion 3: entity-agnostic relative tolerance for provider precision/timing noise in supply coherence |
| [0024](0024-valuation-scalar-semantics-boundary.md) | Valuation Scalar Semantics Boundary | Accepted | Amends ADR 0020/0021/0022 `valuation`-specific language to keep valuation structured and non-directional; reserves market-relative scoring for mispricing |
| [0025](0025-canonical-valuation-evidence-assembly-authority.md) | Canonical Valuation Evidence Assembly Authority | Accepted | Service-owned lossless composition of native Fundamental Valuation Evidence into a distinct Assembled Fundamental Evidence record family; amends ADR 0021 (Layer 2 boundaries) and ADR 0022 (methodology-conditional inputs, persistence, prohibited-methodology clarification); relies on ADR 0020 strict-known replay without amending it |
| [0026](0026-canonical-comparative-valuation-methodology.md) | Canonical Comparative Valuation Methodology | Accepted | First-entity-class peer authority, eligibility, compatible-metric, immutable-record, replay, confidence, missingness, and fail-closed activation contract |
| [0027](0027-canonical-market-validation-composition-authority.md) | Canonical Market Validation Composition Authority | Accepted (architecture only, effective on merge under #801) | No runtime implementation, rank, score insertion, Shadow pilot or activation. Composition ownership, exact-version adapters, family normalization contracts, `WeightEngine` boundary, correlation groups and caps, residual independence, immutable composition snapshots, replay, fail-closed behavior, activation, canary, rollback, and downstream boundaries for the valuation family |
| [0028](0028-evidence-assembly-supporting-authorities.md) | Canonical Evidence Assembly Supporting Authorities | Accepted (revision 9) | Accepted architecture for Methodology Contract ownership in `hunter.valuation_methodology`; observation-only `FundamentalEvidenceRecord`; one canonical upstream Evidence Semantic Input Authority in `hunter.evidence_semantic_inputs`; immutable policy/output records, strict-known replay, correction/provenance, Evidence-Semantics-only consumption, exact semantic lineage into assembled evidence, and accepted amendments to ADR 0021 and ADR 0025. Architecture is accepted; production implementation remains incomplete and is tracked by Issues #194, #195, #196, and #197. Issue #190 remains blocked until #197 concludes `IMPLEMENTABLE`. Historical Issue #193 acceptance contribution: `a71af2420ee0527ba7bf845068da675c7c3d0f82`; current substantive ADR-bearing commit: `1fdffad39e4beee0990d3680980ba31583813885`. PR #198 (head `f712af8a62b40fbd80b6c213d2fe3f9562d0f72e` against base `0f1e6dda4d6f7acdaf6a8e91383d4e61203425c5`) received GitHub review approval (APPROVED by `fafa33`, submitted 2026-08-05T20:47:48Z); PR review decision: APPROVED. |
| [0029](0029-hunter-development-methodology.md) | Hunter Development Methodology | Proposed | Risk-scaled lifecycle for significant AI-assisted changes, independent review, knowledge extraction, and merge governance |
| [0030](0030-hunter-intelligence-evolution.md) | Hunter Intelligence Evolution | Proposed | Four-layer evolution across Domain, AI, Engineering, and Architectural Intelligence |
| [0031](0031-ai-context-prompt-intelligence-foundation.md) | AI Context and Prompt Intelligence Foundation | Accepted | Evidence Intelligence-specific provider-independent intent, exact `EvidenceSpan` resolution and selection, observable missingness/omission, deterministic allocation and prompt artifacts, conditional exact pre-model reconstruction, proposal-only authority, deferred generic ownership, and zero-LLM governance preservation |
| [0032](0032-project-agnostic-prompt-intelligence-core.md) | Project-Agnostic Prompt Intelligence Core and Project Adapter Boundary | Accepted | Project-neutral ownership/dependency boundary, evidence-gated admission of concrete shared contracts, consumer-owned authority/persistence, ADR 0031 identity preservation, and future extraction criteria; no external-project contract equivalence is asserted |
| [0033](0033-source-handling-classification-authority.md) | Source Handling Classification Authority | Accepted | Assigns exclusive ownership of authoritative source-handling facts and of governed source-handling policy — deciding processing, retention, reconstruction, access, and deletion — to the Evidence Intelligence consumer-side Source Handling Authority, closing only the authority gap ADR 0031 left open; retention is one derived outcome, not the extent of the authority; binds safety invariants (caller/provider input is never authority, handling permissions are derived, simultaneous restrictions are not collapsed, unresolved or conflicting authority is `BLOCKED`, no permissive fallback), historical/replay invariants (immutable versioned authority, superseding corrections, cutoff-knowable replay, explicit absence, bytes are not proof of authority), and the persistence invariant (independently resolve, rederive every relevant handling decision, verify, reject; never trust caller-supplied classification, policy, decision, or decision identity); mechanics are deferred to a separate design and implementation contract; governed by [ADPR-0008](../architecture-records/ADPR-0008-source-handling-classification-authority.md); `EvidenceSpan` unchanged, `EvidenceContextSourceReference` not redefined, no analytical authority |
| [0034](0034-evidence-intelligence-model-adapter-provider-attempt-boundary.md) | Evidence Intelligence Model Adapter and Provider Attempt Boundary | Accepted | Consumer-owned, provider-neutral Evidence Intelligence Model Adapter contract with subordinate provider-specific transports; Model Adapter ownership of execution-profile, provider-request, model-attempt, single-use handoff, append-only outcome, and response-capture lineage; transports limited to wire transformation and network mechanics with no canonical artifact, Source Handling, validation, routing, or repository authority; immutable upstream `EvidencePromptArtifact` identity and fail-closed capability compatibility; strict-known attempt-time Source Handling re-resolution bound atomically into a single-use handoff; durable-before-send immutable attempt with append-only terminal outcome; explicit uncertain delivery, idempotency/reconciliation, retry-as-new-attempt, and response-captured-persistence-failure semantics; per-category Source Handling control of durable request/response evidence with explicit governed unavailability; structural credential exclusion; historical reconstruction never satisfied by re-invocation; legacy `AIExtractionProvider`/`SecureAIProviderRunner` coexistence without retroactive lineage; 23 conformance obligations gating concrete provider implementation and provider activation, leaving any separately authorized non-provider lifecycle work to its own governance. Architecture: Accepted under Issue #301. Implementation: Phase A pre-dispatch foundation only (Issue #303), not activated; no provider transport, credential, live invocation, `ProviderResponseArtifact`, `ResponseValidator`, or routing exists, and the transport/response conformance obligations remain unsatisfied future gates. The legacy `AIExtractionProvider` / `SecureAIProviderRunner` path remains outside this boundary and satisfies none of its obligations. Governed by [ADPR-0009](../architecture-records/ADPR-0009-evidence-intelligence-model-adapter.md); `ResponseValidator` and multi-provider routing remain separately governed and deferred; no runtime implementation, provider activation, or credentials authorized |
| [0035](0035-evidence-intelligence-response-validator-boundary.md) | Evidence Intelligence ResponseValidator Boundary | Accepted | Accepted `ResponseValidator` architecture including the owner-authorized Issue #338 / PR #339 transient-isolation and durable one-event reservation amendment. The amendment becomes binding when PR #339 merges; it adds protected transient capture/consumption, non-durable body transfer, ADR 0035-owned restart-surviving reservation, refusal/retry semantics, and Phase-A-compatible fresh-capture lineage without changing ADR 0031/0033/0034 authority. Phase A remains implemented but unactivated under Issue #332. Runtime implementation of the amendment remains separately authorized; PR #335 stays blocked until this acceptance transition is merged. |
| [0036](0036-source-handling-design-implementation-contract.md) | Source Handling Design and Implementation Contract | Accepted | Binding realization of the ADR 0033 design and implementation contract: dedicated `SourceHandlingAuthorityService` sole-publisher ownership of the four record families (`FACT`/`POLICY`/`FIELD_CATEGORY_REGISTRY`/`AUTHORIZATION_RULE`) with bounded genesis bootstrap; `authorization_id`-bound signed `PublicationAuthorization`; fail-closed `UNKNOWN` semantics; callable `SourceHandlingAuthorityResolver`; transient-before-persistence Issue ingress ordering; strict-known correction/replay; additive migration and fail-closed rollback. Accepted under Issue #402. Runtime implementation is separately governed by Issue #407 and is not represented as complete. |
| [0037](0037-github-native-issue-agent-execution.md) | GitHub-Native Issue Agent Execution and Railway Retirement | Accepted | Issue #560 architecture/FMEA, revision 3, incorporating owner decisions B-1 to B-8 and OD-1 to OD-6 and the Slice-0 live sandbox proofs. Retires Railway and the parallel fallback/n8n authorities with no always-on replacement. Four isolated trust domains. Durable authority: signed, provenance-checked, CAS-updated per-Issue ledger on forward-only `hunter-state/**` branches anchored by a no-bypass ruleset; rollback is rejected for `GITHUB_TOKEN` and the admin (live), and anchor tampering is detected. Sealed artifacts are transport only, bound by artifact id. States: `AUTHORIZED -> RESULT_BOUND -> VALIDATED -> PUBLISHED -> COMPLETED \| FAILED`. Accepted 2026-10-04 by owner decision on Issue #560. BLK-1 was closed by the live A-3 proof (sandbox commit `0a8e4649…` Verified). Implementation: through S5b; the S6 bootstrap runtime and repository-pinned trust roots are delivered (PR #562, PR #564) while S6 stays owner-gated (bootstrap not yet dispatched). |
| [0038](0038-source-handling-github-native-authority-store.md) | Source Handling Authority Store on the GitHub-Native Anchored Ledger | Accepted | Accepted, binding amendment of ADR 0036 §4 and §9 only (Issue #560, OD-5). Moves `SourceHandlingAuthorityRepository` from Railway SQLite to the forward-only, ruleset-anchored branch `hunter-state/v1/source-handling`: one transaction per commit, lease CAS, existing tamper evidence plus chain, provenance and anchor integrity, public-safe schema (otherwise `BLOCKED`), K_SH rotation and re-bootstrap, no legacy migration, fail-closed rollback. Reaffirms the rest of ADR 0036 and ADR 0031/0033. Accepted 2026-10-04 (OD-5) together with ADR 0037. Runtime implemented in ADR 0037 S6 (PR #562; trust roots PR #564). |
| [0039](0039-review-knowledge-remediation-loop.md) | Review → Knowledge → Prevention → Remediation Loop on the GitHub-Native Lifecycle | Accepted | Accepted, binding amendment of ADR 0037 D6/D9 and of the automatic-learning design's non-goals (Issue #560, owner decisions RD-1…RD-6, 2026-10-04). Reviewer findings are ingested idempotently into an anchored knowledge ledger (`hunter-state/v1/knowledge`) that DPM overlays before implementation; hybrid classification accepted only behind a RED→GREEN proof; finding-driven bounded remediation of Hunter-agent PRs through the S3–S5 lifecycle with fast-forward-from-bound-head publication; registry/RFD promotion inside the remediation commit by trusted plumbing; exact-thread reply and resolution only after exact-head proof. Runtime not yet implemented (Slice S5b). |
| [0040](0040-discovery-candidate-universe-admission.md) | Governed Discovery Candidate Universe Admission | Accepted | Owner-accepted architecture under Issue #666 after independent re-audit; Market Validation Universe Membership Authority owns only governed membership, distinct canonical economic entity per target, immutable strict-known manifest, isolated candidate run and unchanged 50-entity minimum. Implementation and activation not authorized by this ADR. |
| [0041](0041-issue-agent-codex-governed-fallback.md) | Governed Codex Fallback Execution for the GitHub-Native Issue Agent | Proposed (revision 4) | Owner-approved interim direction; fallback requests wait for the owner's explicit approve/reject label with no deadline and no held runner, implemented on the Issue #390 branch but inert and not operational until provisioned and verified end to end; amends ADR 0037 D1/D8 only: at most one ledger-admitted Codex fallback after a probe-verified recoverable Kilo provider failure, dual-sealed handoff to a distinct fallback key, one new `FALLBACK_AUTHORIZED` state, a sudo-free attested macOS fallback executor, an owner-attended per-run ChatGPT Pro session (no unattended zero-cost credential is officially supported for this public repository), and an unchanged exact-head proof chain. Not binding; the fallback is not operational

## Creating a New ADR

1. Copy `TEMPLATE.md`.
2. Assign the next zero-padded number.
3. Use a lowercase hyphenated filename: `NNNN-short-title.md`.
4. State the decision in architectural terms rather than implementation convenience.
5. Identify affected authority, compatibility, replay, persistence, migration, and unavailable-state boundaries where applicable.
6. Cross-reference the ADR from dependent canonical documents.
7. Update this index in the same governed change.

## Ownership Boundary

This README owns:

- ADR format;
- ADR status semantics;
- ADR lifecycle rules;
- the accepted ADR index.

It does not own:

- canonical document precedence;
- constitutional governance;
- the architecture defined by individual ADRs;
- implementation scope;
- runtime behavior;
- development workflow.

Those responsibilities remain with their respective canonical owners.
