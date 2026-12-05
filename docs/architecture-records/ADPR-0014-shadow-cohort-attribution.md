# ADPR-0014 — Shadow-only cohort attribution for an exact settlement

## Metadata and status

- Status: READY_FOR_REVIEW
- Version: 1.0; governing issue #801; operational evidence history #666.
- Reviewed baseline requested: `e91b4ab7e2580092d37c53c0d3ed0c597e7f1213`.
- Related: ADPR-0004 and the Proposed ADR 0027. This record neither supersedes ADPR-0004 nor accepts or amends any ADR.
- Authority: preparation only; owner authorized submission for independent review, not implementation, activation, merge, or change in trust.

## Problem, scope and non-goals

An authorized identity and a verified token burn demonstrate neither expenditure on those burned units nor independently attributable revenue. Hunter needs to decide whether it can preserve a publisher-policy allocation in an isolated Shadow diagnostic without confusing it with observed flow or admitting it to any analytical input. The separate decision whether to accept ADR 0027 remains unmade. The diagnostic would concern one exact signed representation and one closed accounting window; no other settlement, production scoring, Timing, downstream recommendation, or provider trust change is in scope.

The current alternative is explicit unavailability under ADR 0020. A real decision is necessary because silent reuse of the accounting figure would alter evidence semantics and weighting, not merely populate a report field.

## Evidence and uncertainty

| Fact or claim | Authority | Limitation |
|---|---|---|
| 7,770,211 SKY burned in block 26478347, receipt index 120, log 357 | [Verified receipt trie proof in #666](https://github.com/fafa33/Project-Hunter/issues/666#issuecomment-7438925770); recomputed root against previously verified finalized Ethereum header | Token quantity only; not revenue, fiat value or cost of particular burned units |
| October blocks 26093738–26316188 inclusive; 974 swaps and 3,214,200 USDS | [Pinned issuer worksheet](https://github.com/soterlabs/settlement-cycle/blob/c91d1493604032a46b7842ff002007fc8d2e9254/settlements/tmf/2026-10/summary.md) and [full indexed cohort cross-check](https://github.com/fafa33/Project-Hunter/issues/666#issuecomment-7439075685) | Indexed aggregate with 971 payments not independently verified in this packet |
| Three exact payments, 3,300 USDS each | Same #666 evidence; independently matched finalized-block receipt roots and canonical payment logs | 9,900 USDS proven for these three transactions only; no extrapolation |
| 584,400 USDS is the 10/55 retrospective allocation of the published October spend | [Published TMF policy](https://forum.skyeco.com/t/treasury-management-function-tmf-configurations/28153/10) and exact arithmetic | Policy-reported attribution; not a USD quote, tranche accounting proof, receipt-level allocation, or a future budget |
| Timing returns insufficient across 50 exact candidate identities | Same #666 evidence; isolated replay at original cutoff, not a new strict-known timing record | More market requests or a valuation rule do not fill other engine dependencies |

No assumption of revenue-to-payment tracing, exact-token-lot continuity, USDS–USD parity, accepted policy authority, or eligibility follows from these records. The review should assess whether the diagnostic is worth preserving if complete independent receipts, proof of funding origin or a methodology cannot be obtained. Unavailable proof remains unavailable.

## Options and material comparison

| Option | Semantic boundary and risk | Verification, impact and rollback |
|---|---|---|
| A. Keep unavailable | Current ADR 0020 behavior; lowest risk. Publisher and chain evidence remain separate audit material. No new diagnostic. | No persistence or consumer changes. Reject if a concrete audit need cannot be met from existing evidence reports. |
| B. A non-scoring Shadow accounting diagnostic | Preserve the attributed estimate and unverified assumptions as separate, typed facts. Its value is auditability, not ranking. Main risk is later misreading the estimate as observed value. | Demand exact representation/window, pinned policy version, independent sample and explicit missing cohort counts; isolate output with no live consumers and an off switch. Reject if any analytical consumer admits the diagnostic or ledger provenance cannot replay. |
| C. Require end-to-end attribution before anything feeds valuation | Strongest evidence requirement; receipts, accounting/funding provenance, eligibility, methodology, currency and timing all remain independent gates. Expensive and potentially unprovable with fungible treasury balances. | No opening of the existing gate without independently proven evidence and accepted ADR/implementation. Reject any design that relaxes the authority boundary or fabricates a proof gap. |

Carry B to independent review as a diagnostic only; keep A operative unless and until the authorized decisions change. C is the boundary for an attributable monetary valuation claim; B is not an alternate valuation or a bridge around C. Reject a legacy-weight injection, accepting the publisher amount as payment, using transfers to the same treasury as proof of unique funding, multiplying by spot, or merging ADR 0027 text as a status-only acceptance.

## Ownership, lifecycle, negative cases

- Authorization continues to come from ADR 0040. Existing evidence/valuation services own what they currently own. If later approved, a diagnostic has no write access to immutable source evidence, no right to change input eligibility and no scoring contract.
- Any proposed diagnostic must show exact economic claim and representation, closed window, unique source identities, policy version, diagnostic effective time and true acquisition/known times, and replays anchored to the available receipts. Preserve USDS denomination and uncertainty in separate fields. Correction must append lineage, not rewrite historical reports.
- Try to falsify with duplicate or reordered entries, wrong contract/chain, conflicting policy versions, evidence after cutoff, a changed allocation, missing receipts or unproved currency conversion, and the same lineage appearing in multiple categories. Verify deterministic replay and that no legacy weight, ranking, Baseline, Production or downstream consumer can see a contribution. Unsupported or incomplete data stays explicitly unavailable for valuation.
- Separate ADR 0027 verdict on authority and the single composition owner, exact version adapters, strict-known replay, atomic persistence, lineage intersection and caps, disjointness, calibration, exact-once WeightEngine boundary, failure modes, rollback and separately approved activation. Evidence gaps cannot be replaced with numeric defaults. No thresholds, new trust roots or execution permissions are selected by this preparation.
- Migration and rollback: zero migrations or runtime changes in this contribution. Any later diagnostic must be isolated and removable without changing the existing eligible evidence, receipts, scores or activation state.

## Readiness and traceability

Ready for independent preparation review, **not READY_FOR_ADR**. Open decisions: whether a diagnostic should exist at all; who owns its immutable records if permitted; which evidence a distinct valuation methodology would accept; and the independent review and acceptance status of ADR 0027. No reviewer verdict, runtime implementation, or activation recorded. See Issue #801 for exact review criteria; #173, #177, #178 and #179 are historical and are not an acceptance substitute.
