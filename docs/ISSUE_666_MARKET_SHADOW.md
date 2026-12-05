# Issue #666: authenticated Market Shadow contract input

`hunter market-validation shadow` is an explicit Shadow-only command. It reads pinned public trust material, the protected GitHub Anchor, and read-only snapshots of Registry and Membership history. The CLI cannot select filesystem or Anchor trust inputs. The operator provisions one local JSON file at `~/.hunter-trust/membership-v1/shadow-runtime.json`, with mode `0600` under private operator directories and these keys: `schema_version` (`hunter-shadow-runtime-v1`), `shadow_trust` (path of the existing private public-key manifest), `membership_db` and `registry_db` (approved read-only snapshot sources), `discovery_config` (the scheduler's approved config), `ruleset_id` and `ruleset_updated_at` (existing Anchor pin). All file values must be canonical absolute paths to existing regular files owned by the operator or root and not writable by other users. The scheduler config must still use absolute Inventory and Registry paths. Do not copy private keys into this profile or give an agent write access to it. Missing or invalid provisioning stops Shadow. The CLI only accepts request/wait budgets and the verified local resume ID. No key generation, signing, Registry writes, or baseline acquisition is required. It attaches to the **existing Discovery CapacityLedger** without initializing the Registry schema. Both Discovery and Shadow use the `coingecko_keyless` quota group for list, markets and contract endpoints: up to five total starts in any rolling minute, at least 12.1 seconds apart, and no new request while an eligible previous request remains in flight. A 429 atomically records one provider-wide cooldown, honoring the longer of Retry-After or bounded exponential backoff; a process restart does not reset it. Legacy keyless requests and cooldowns already in that ledger also count during cutover. The provider may still enforce a lower shared IP quota. The separate Shadow checkpoint retains only observed market evidence, not an independent provider budget.

The Shadow command does not create an alternate quota database if configuration is missing or legacy. For a live cutover, deploy both consumers and the new inventory together; do not run a pre-change Discovery process beside the new Shadow consumer. Until separately approved, use an isolated Discovery ledger for trials. Never copy membership records into the quota ledger or run Shadow against the protected membership database as a quota store. Other providers and the separate Baseline acquisition route are unchanged.

ADR 0040 remains responsible for authorization and the minimum of 50. For market collection, the command joins an included candidate to an exact, uniquely signed Registry claim with the same evidence digest and observation time. For a supported chain, the CoinGecko contract endpoint must report the same platform and address. The response is accepted as the provider's coin-level snapshot, not as proof of individual venue liquidity, an issuer statement, or a chain seal. Native assets without a contract are not assigned a provider ID by name or symbol.

Each response is checked against its real retrieval and observation time and passes the existing acquisition normalizer and validator. Only the canonical acquisition sources and Market Validation runner score these inputs. Other project engines are not copied from the Baseline by an alias. A contract match does not imply a Qualified decision. A provider ID resolved to multiple signed entities fails closed for all of them.

A run records response data, receipt, and ranking under its own `reports/market_validation_shadow/contract-...` directory. The receipt separates signed identities, supported bindings, accepted evidence, rejected observations and incomplete provider attempts. It ties output to the verified Anchor and the exact cutoff. Replays use the same in-run snapshot, without backdating newly fetched data. The command does not subscribe or enable a schedule, merge, or activate Production.

Regression boundary: DPM PRH-174 and `tests/test_shadow_market_binding.py`. Future changes must not widen allowed chains, native assets or engines by ticker/slug substitution; they require a separate identity/provenance proof for the input involved.

Pacing regression boundary: PRH-168 and `tests/test_shadow_pacing.py` cover pace across restart, both directions of cooldown between Discovery and Shadow, atomic concurrent reservations, interrupted sends, and fresh evidence reuse. `tests/test_global_discovery_candidate_registry.py` covers the documented inventory, retry metadata, and preservation of partial Discovery progress. The two paths must never open independent quota stores for the same keyless connection.

DFF-112: the Membership Authority reconciles current signed Registry state and anchored Membership at the same cutoff before applying the 50-entity minimum. A changed or no-longer-eligible claim is not counted; a still-eligible native entity may have no market observation. DFF-113 (related to DFF-064): the anchor-bound attempt cursor rotates across restarts even after a lookup yields no trusted observation; it is not evidence or a quota override.

DFF-114: a confirmed connection or response-read timeout is provider unavailability and completes the shared reservation as failed. It does not erase the sent attempt, trigger an immediate retry, or count as evidence. Shadow can continue within the normal quota; an uncertain process interruption still retains its in-flight protection.

## Native feed and Timing readiness (Shadow only)

The optional operator-owned `native_proof_directory` contains bounded, private
content-addressed evidence files (`<sha256>.json`). It is not a coin-ID allowlist
or an authority. The signed Registry claim and anchored Membership must already
agree on the same candidate, entity, representation, observation and source
digest. The source packet at that exact digest must attest
`hunter-native-market-proof-v1`, CoinGecko, the exact provider ID, and
`native-only` scope. It retains separate hashed identity and provider-scope
evidence; both byte digests are rechecked. The scope observation must be fresh,
timezone-aware and knowable when the Registry observation was made. A native
classification with a wrapped or contract coordinate is not a valid native
lookup. Retain the original evidence; do not convert an unsigned pilot receipt
or hand-authored ticker mapping into an accepted packet. The existing proof
producer and signers, not this consumer, attest the semantic evidence. No
signer, scope exception, or key is added here.

Exact accepted native IDs use `coins_markets` batches of at most 50 on the
existing pacing lane and quota ledger. Each batch consumes one reservation.
If the request or wait budget runs out, unsent IDs stay eligible on resume
without refetching fresh observations. The same checkpoint supports contract
and native observations. Duplicate IDs across either family, omitted responses, future
rows and changed scope proof bytes do not become evidence. A failed
reservation is not a provider request, and the HTTP status test must not be
substituted with a batch size. These checks extend PRH-174 and PRH-168 in the
signed ingress, Shadow binding and pacing regression tests.

The receipt reports missing Timing inputs by exact admitted identity at the
same cutoff. It does not import historical or Baseline rows by alias, call the
Timing writer, change Ranking, or turn a market quote into Timing. The live
pilot has 47 market identities and no publishable Timing: the existing
canonical assembly defers Valuation, Comparative Valuation, Mispricing,
Asymmetry and Necessity Gap, among other missing evidence. Readiness is an
explicit diagnostic, not a phase or entry recommendation. Existing pilot
Registry records still point to original identity evidence; they must not be
silently rewritten to reference new scope packets.

### Current dependency boundary

* Observed market facts can be collected and replayed in Shadow for exact
  authorized representations. They are evidence, not fair value. ADR 0021
  and ADR 0025 require separate cash-flow/value-capture and methodology
  references for canonical Valuation. An observed quote does not create these.
* Mispricing remains upstream-owned. It requires the exact canonical fair-value
  record and compatible market fact with the same representation, currency,
  supply basis, and strict-known window. Neither Acquisition nor Timing
  may calculate it as a fallback.
* Timing input accepted by Market Validation is the existing immutable
  canonical assessment per ADR 0020, with actual effective, recorded and known
  times plus exact evidence lineage. This Shadow command does not synthesize
  those records or change scores. ADR 0027 is architecture-only; separate
  owner authorization is required for implementation of its composition
  adapters, and their outputs are not authorized for Timing.
* BNB (legacy Ethereum metadata; WBNB is separate), FRAX (FXS migration and
  WFRAX/bridged listings), and Mantle (Ethereum and Mantle representations
  under one provider ID) remain explicit missing market evidence until
  exact native-only price, capitalization and volume can be demonstrated.
  A DEX pair, a wrapper contract, and an aggregate cross-chain CEX listing
  are not interchangeable. No provider or paid service is added.

A readiness audit of the approved market-fact registry found exact canonical
bindings for BTC and SKY only. Their existing coin-detail source is a distinct
contract from the Shadow batch response. Do not copy its authority to an
unregistered listing or use a symbol to connect Membership and valuation
identities. The approved next proof is an isolated, exact-version,
read-only dependency audit for one signed candidate with an existing
canonical MarketFact, SupplyBasis, FundamentalEvidence, ValueCaptureRule
and Methodology. If any record is absent or mismatched, report which one.
This audit can proceed within #666. Implementing ADR 0027 composition,
permitting its output in Timing, or changing the required Timing dependency
contract would instead require an explicit governed decision; none is done
by this patch.
