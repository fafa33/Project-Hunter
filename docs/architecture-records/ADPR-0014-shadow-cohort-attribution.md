# ADPR-0014 — Shadow-only cohort attribution for an exact settlement

## Metadata and status

- Status: READY_FOR_REVIEW
- Version: 1.1 (proposed response to #801 independent findings P1–P3); governing issue #801; operational evidence history #666.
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

## Exact diagnostic envelope (not canonical eligibility)

- Anchor digest `87957d25bbf0aaa93c1eb4dd0af5eafa81a22d079e20dfb6a6168a2443415d6a`; membership manifest `2dff512d0694a956ee458c2992aba7dddc7757981c3f88cbca423387e1ef5a` from live receipt `contract-63f22083e416491bb0578b57dc673e3b`. Signed entity `economic:sky-protocol-governance`; exact Registry digest `1300ada5364148af6d0cad286d705ca55f15e5188e0aad9cec7320c937a26f2b`; representation `eip155:1/erc20:0x56072c95faa701256059aa122697b133aded9279`. The membership run cutoff was 2026-12-05 13:22:33 UTC; it does not pre-authorize subsequent observations as known then.
- October accounting window: 2026-10-01 through 2026-10-31 UTC; blocks 26093738–26316188 inclusive. MSC-14 burn was a separate later event: 2026-11-23 14:11:47 UTC, block 26478347, transaction `0x4babaf4be2f91bdcf19e8c7213144ed0481d05ac468bb27aae24de272a644e29`, receipt index 120, log 357. Do not equate settlement execution with October knowledge or payment.
- Evidence digests and observed verification coordinates: burn proof `b1b8a71d00d73dc32847699c9efce815fcad8c0c8c575d45ce1c37fe1d9d802a` (December 5, 13:39:09 UTC); indexed-cohort audit `fc7854ee8d8dac59cc9b917b9c464e83df8eb1520ce15852bca7ff74f7615e24` (December 5, retrieved pages through 13:47:32 UTC); sample proof `0dbba6ddcf324cdc0d74b21865addc9f5619446eff465118abb1f00805cd44eb` (December 5, 13:49:13 UTC). Exact timestamps and scope are in the sealed source receipts referenced in #666. Verification/retrieval times are not canonical recorded or known times; unknown per-dependency coordinates remain UNKNOWN. The proposed later diagnostic cutoff is December 5 at 13:51 UTC, for examining this packet only. Any dependency with UNKNOWN or post-cutoff coordinates is labeled ineligible for strict-known input selection or valuation; the diagnostic cannot claim these data were knowable in October.

The immutable publisher reference inspected for the 10/55 retrospective allocation is [the October TMF worksheet](https://github.com/soterlabs/settlement-cycle/blob/c91d1493604032a46b7842ff002007fc8d2e9254/settlements/tmf/2026-10/summary.md), Git blob `2ac8ea70f7292932059344b193af36c4754f9963`, SHA-256 `301bff8f3eee22f05dcf4cb57a70153be5af04210e53eebb610144e515dbb6de`, bytes checked at 2026-12-05T15:42:47Z. This is issuer-policy evidence, not a Hunter-authorized valuation rule. The forum citation is contextual. Exact bytes were verified after the proposed 13:51 packet cutoff, so this verification is excluded from that historical replay; it may appear as an audit-only annotation at a later actual cutoff. The canonical policy known-at coordinate remains UNKNOWN without its own accepted record. Unknown or unfixed policy versions are unavailable for strict-known selection. The underlying receipt artifacts were rehashed against their published digests; this checks custody, not acquisition time or proof eligibility.

## Options and material comparison

The audit task is to reproduce, at one specified reporting cutoff, the distinction between an observed burn, a policy-reported USDS allocation, an independently verified payment sample, and the missing funding linkage. Today the reader must reconcile two evidence comments and multiple receipt digests manually; the current evidence reports do not render those labels and their cutoff together. Full valuation evidence and independent governance remain common constraints under all three choices, not a pilot alternative.

| Option | Owner, storage and allowed readers | Reproducibility, exposure, cost and reversibility |
|---|---|---|
| A. Existing evidence reports only | Issue #801 owner maintains static audit references; no new renderer, record type or process. Owner and independent reviewers read the existing scoped packet. | Already usable manually; no new exposure or operating cost. Retain if a combined view has no material audit benefit. |
| B. Ephemeral offline audit-only rendering | Issue #801 owner would operate a separately approved read-only rendering process over pinned copies. Only its explicit reviewer/owner output is allowed; no new durable record, service, network or market-authority credentials. No analytic or automated readers. | Deterministic reconstruction from content hashes and a declared cutoff; modest verification effort. Delete the temporary output to roll back. Reject if a retained diagnostic has a demonstrated audit requirement that cannot be met by re-rendering, or any consumer can access it. |
| C. Isolated persistent diagnostic | Would require a separately approved audit owner, private destination and allowlisted owner/reviewers, versioned retention and append-only correction, without any production or ranking readers. No destination is authorized now. | Adds correction/history support but also a new durable access surface and migration/rollback cost. Reject without a proven requirement that cannot be met by B or proof of isolation and deletion/rollback. |

Submit B as the conservative candidate, retain A as current behavior, and defer C. If B is later approved, use a read-only offline process with no evidence-store, CLI import, API, scheduler, export or valuation/ranking integration. Automation and service accounts must not have a read path to its outputs. Independently demonstrate unchanged valuation missingness, Timing, ranking, Baseline and Production for present, absent, malformed, and disabled diagnostics; validate that no write, import or export path crosses the boundary. A zero weight does not satisfy this test.

## Ownership, lifecycle, negative cases

- Authorization continues to come from ADR 0040. Existing evidence/valuation services own what they currently own. If later approved, a diagnostic has no write access to immutable source evidence, no right to change input eligibility and no scoring contract.
- Any proposed diagnostic must show exact economic claim and representation, closed window, unique source identities, policy version, diagnostic effective time and true acquisition/known times, and replays anchored to the available receipts. Preserve USDS denomination and uncertainty in separate fields. Ephemeral option B creates no independent correction ledger or durable diagnostic record. It re-renders from pinned source and correction lineage only; a separately authorized persistent option must retain append-only correction history without rewriting the source or historical reports.
- Try to falsify with duplicate or reordered entries, wrong contract/chain, conflicting policy versions, evidence after cutoff, a changed allocation, missing receipts or unproved currency conversion, and the same lineage appearing in multiple categories. Verify deterministic replay and that no legacy weight, ranking, Baseline, Production or downstream consumer can see a contribution. Unsupported or incomplete data stays explicitly unavailable for valuation.
- Separate ADR 0027 verdict on authority and the single composition owner, exact version adapters, strict-known replay, atomic persistence, lineage intersection and caps, disjointness, calibration, exact-once WeightEngine boundary, failure modes, rollback and separately approved activation. Evidence gaps cannot be replaced with numeric defaults. No thresholds, new trust roots or execution permissions are selected by this preparation.
- Migration and rollback: zero migrations or runtime changes in this contribution. Any later diagnostic must be isolated and removable without changing the existing eligible evidence, receipts, scores or activation state.

## Readiness and traceability

Ready for independent preparation review, **not READY_FOR_ADR**. Open decisions: whether a diagnostic should exist at all; who owns its immutable records if permitted; which evidence a distinct valuation methodology would accept; and the independent review and acceptance status of ADR 0027. No reviewer verdict, runtime implementation, or activation recorded. See [Issue #801's independent findings](https://github.com/fafa33/Project-Hunter/issues/801#issuecomment-7439862969) for the revision basis and targeted re-review criteria; #173, #177, #178 and #179 are historical and are not an acceptance substitute.
