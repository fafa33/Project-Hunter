from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hunter.execution.clock import Clock, SystemClock
from hunter.execution.identity import identity
from hunter.market_validation.configuration import load_market_validation_config
from hunter.onchain.adapters import EVMJsonRpcAdapter, EVMProviderUnavailable, RpcAttemptBudgetExhausted
from hunter.onchain.configuration import OnChainConfig, load_onchain_config
from hunter.onchain.dex import (
    V2_SWAP_TOPIC,
    V3_SWAP_TOPIC,
    decode_swap_log,
    verify_pool_identity,
)
from hunter.onchain.evidence import (
    CORROBORATION_POLICY,
    DEFAULT_SWAP_RPC_REQUESTS,
    TRANSFER_TOPIC,
    CapitalFlowEvidenceError,
    as_observation,
    configured_signing_key,
    has_independent_corroboration,
    observation_comparison_value,
    receipt_log_digest,
    sign_observation,
    signature_id,
)
from hunter.onchain.models import (
    AssetConfig,
    CapitalFlowRecord,
    CapitalFlowSnapshot,
    DexPoolConfig,
    FlowCategory,
    OnChainSurface,
    RawOnChainObservation,
)
from hunter.onchain.registry import SurfaceRegistry
from hunter.onchain.repository import OnChainRepository

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
SWAP_IDENTITY_RPC_CALLS = 4
MIN_SWAP_RPC_BUDGET = SWAP_IDENTITY_RPC_CALLS + 3
_ADDRESS_PATTERN = re.compile(r"0x[0-9a-f]{40}")


class CapitalFlowEngine:
    def __init__(
        self,
        config: OnChainConfig | None = None,
        repository: OnChainRepository | None = None,
        adapters: dict[int, EVMJsonRpcAdapter] | None = None,
        evidence_signing_key: Ed25519PrivateKey | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.config = config or load_onchain_config()
        self.clock = clock or SystemClock()
        self.evidence_signing_key = (
            evidence_signing_key if evidence_signing_key is not None else configured_signing_key()
        )
        self.repository = repository or OnChainRepository(
            str(self.config.retention.get("runtime_root", "data/onchain/runtime")),
            signing_key=self.evidence_signing_key,
        )
        self.registry = SurfaceRegistry(self.config)
        self.adapters = adapters or {
            chain.chain_id: EVMJsonRpcAdapter(chain)
            for chain in self.config.chains
            if chain.enabled and chain.family == "evm"
        }

    def sync(self, project: str | None = None, end_block: int | None = None) -> tuple[CapitalFlowSnapshot, ...]:
        if not self.config.enabled:
            return ()
        surfaces = tuple(
            surface
            for surface in self.config.surfaces
            if surface.active and (project is None or surface.project == project)
        )
        snapshots: list[CapitalFlowSnapshot] = []
        for surface in surfaces:
            adapter = self.adapters.get(surface.chain_id)
            if adapter is None:
                snapshot = _unavailable_snapshot(surface, "unsupported_chain", ("chain_adapter",))
                self.repository.save_snapshots((snapshot,))
                snapshots.append(snapshot)
                continue
            chain_config = next((item for item in self.config.chains if item.chain_id == surface.chain_id), None)
            acquisition_budget = chain_config.acquisition_rpc_budget if chain_config else 40
            try:
                with adapter.request_budget(acquisition_budget):
                    states = adapter.check_providers()
                    self.repository.save_provider_states(states)
                    if not any(state.status in {"healthy", "degraded"} for state in states):
                        snapshot = _unavailable_snapshot(surface, "provider_unavailable", ("live_provider",))
                        self.repository.save_snapshots((snapshot,))
                        snapshots.append(snapshot)
                        continue
                    finalized_block = adapter.finalized_block_number()
                    selected_end_block = finalized_block if end_block is None else end_block
                    if selected_end_block < 0 or selected_end_block > finalized_block:
                        raise EVMProviderUnavailable("requested block is not finalized")
                    block = adapter.block(selected_end_block)
                    block_hash = str(block.get("hash", ""))
                    end_timestamp = adapter.block_timestamp(selected_end_block)
                    start_block = max(0, selected_end_block - self._block_window(surface.chain_id, "24h") + 1)
                    observations, signatures, acquisition_unavailable = self._observations(
                        surface, adapter, start_block, selected_end_block, block_hash, end_timestamp
                    )
                    swap_observations, swap_signatures, swap_unavailable = self._surface_swap_observations(
                        surface, adapter, start_block, selected_end_block, block_hash, end_timestamp
                    )
                    evidence = observations + swap_observations
                    signatures = signatures + swap_signatures
                    acquisition_unavailable = tuple(sorted({*acquisition_unavailable, *swap_unavailable}))
            except RpcAttemptBudgetExhausted:
                snapshot = _unavailable_snapshot(surface, "rpc_budget_exhausted", ("live_provider",))
                self.repository.save_snapshots((snapshot,))
                snapshots.append(snapshot)
                continue
            except EVMProviderUnavailable:
                snapshot = _unavailable_snapshot(surface, "provider_unavailable", ("live_provider",))
                self.repository.save_snapshots((snapshot,))
                snapshots.append(snapshot)
                continue
            flows = normalize_flows(
                observations,
                tuple(
                    s
                    for s in self.config.surfaces
                    if s.active and s.project == surface.project and s.chain_id == surface.chain_id
                ),
            )
            snapshot = snapshot_from_flows(
                surface, "24h", start_block, selected_end_block, flows, evidence, end_timestamp
            )
            # Bounded tracked-token evidence is not complete economic coverage.
            snapshot = replace(
                snapshot,
                status="partial",
                completeness=0.0,
                unavailable_fields=tuple(
                    set(snapshot.unavailable_fields)
                    | {"complete_transfer_coverage", "aggregate_economic_flow"}
                    | set(acquisition_unavailable)
                ),
                gross_inflow=Decimal(0),
                gross_outflow=Decimal(0),
                net_external_flow=Decimal(0),
            )
            self.repository.save_acquired_evidence(
                evidence, signatures, surface=surface, signing_key=self.evidence_signing_key
            )
            self.repository.save_flows(flows)
            self.repository.save_snapshots((snapshot,))
            budget_exhausted = bool(
                {"rpc_budget_exhausted", "swap_rpc_budget_exhausted"} & set(acquisition_unavailable)
            )
            if not budget_exhausted:
                self.repository.save_checkpoint(surface.chain_id, surface.project, selected_end_block, block_hash)
            snapshots.append(snapshot)
        return tuple(snapshots)

    def check_providers(self, chain: str | None = None) -> tuple[object, ...]:
        states = []
        for chain_config in self.config.chains:
            if chain and chain not in {chain_config.network, str(chain_config.chain_id)}:
                continue
            adapter = self.adapters.get(chain_config.chain_id)
            if adapter is None:
                continue
            states.extend(adapter.check_providers())
        self.repository.save_provider_states(tuple(states))  # type: ignore[arg-type]
        return tuple(states)

    def reset_provider_cooldown(self, chain: str) -> None:
        for chain_config in self.config.chains:
            if chain in {chain_config.network, str(chain_config.chain_id)} and chain_config.chain_id in self.adapters:
                self.adapters[chain_config.chain_id].reset_cooldown()

    def coverage(self) -> dict[str, object]:
        projects = tuple(project.project_id for project in load_market_validation_config().project_universe)
        with_surface = {surface.project for surface in self.config.surfaces if surface.active}
        snapshots = self.repository.snapshots()
        live = {str(row["project"]) for row in snapshots if row.get("status") == "live"}
        unavailable = sorted(set(projects) - with_surface)
        raw_projects = {str(row["project"]) for row in self.repository.raw() if row.get("project")}
        provider_reachable = {
            str(row["network"])
            for row in self.repository.provider_states()
            if row.get("status") in {"healthy", "degraded"}
        }
        return {
            "projects": len(projects),
            "verified_surfaces": len(self.config.surfaces),
            "projects_with_surface": len(with_surface),
            "adapter_supported_chains": len(
                [chain for chain in self.config.chains if chain.family == "evm" and chain.enabled]
            ),
            "provider_reachable_chains": len(provider_reachable),
            "live_projects": len(live),
            "raw_observation_projects": len(raw_projects),
            "coverage": round((len(live) / max(len(projects), 1)) * 100, 2),
            "unavailable": tuple(unavailable),
        }

    def _observations(
        self,
        surface: OnChainSurface,
        adapter: EVMJsonRpcAdapter,
        start_block: int,
        end_block: int,
        block_hash: str,
        end_timestamp: datetime,
    ) -> tuple[tuple[RawOnChainObservation, ...], tuple[dict[str, object], ...], tuple[str, ...]]:
        existing_rows = {
            f"{row.get('project')}:{row.get('chain_id')}:{row.get('evidence_id')}": row for row in self.repository.raw()
        }
        existing_signatures = {str(row["signature_id"]): row for row in self.repository.evidence_signatures()}
        raw_balance = adapter.native_balance(surface.address, end_block)
        native_acquired_at = self.clock.now().astimezone(UTC)
        rows = [
            RawOnChainObservation(
                project=surface.project,
                chain_id=surface.chain_id,
                provider=adapter.provider,
                endpoint_identity=adapter.endpoint_identity,
                block_number=end_block,
                block_hash=block_hash,
                block_timestamp=end_timestamp,
                observed_address=surface.address,
                acquisition_timestamp=native_acquired_at,
                finality_status="finalized",
                source_reference=surface.source_url,
                # A native balance is an unsigned point-in-time measurement, but
                # it still needs a stable acquisition identity so sibling
                # surfaces and later finalized blocks cannot overwrite each
                # other's provenance.
                evidence_id=identity(
                    "onchain-native-balance",
                    {"chain_id": surface.chain_id, "address": surface.address, "block": end_block},
                ),
                raw_amount=str(raw_balance),
                decimals=18,
                normalized_amount=_amount(raw_balance, 18),
                direction="balance",
                event_type="native_balance",
            )
        ]
        if self.evidence_signing_key is None:
            return tuple(rows), (), ("evidence_signing_key",)
        signatures: list[dict[str, object]] = []
        unavailable: set[str] = set()
        address_topic = "0x" + surface.address.lower()[2:].zfill(64)
        seen: set[str] = set()
        budget_exhausted = False
        for asset in self.config.tracked_assets:
            if asset.chain_id != surface.chain_id or not asset.contract_address:
                continue
            for topics in ((TRANSFER_TOPIC, address_topic), (TRANSFER_TOPIC, None, address_topic)):
                try:
                    logs = adapter.logs(
                        address=asset.contract_address, from_block=start_block, to_block=end_block, topics=topics
                    )
                    log_acquired_at = self.clock.now().astimezone(UTC)
                    log_endpoint = adapter.endpoint_identity
                    for log in logs:
                        try:
                            topics_raw = [str(item).lower() for item in log["topics"]]
                            if (
                                len(topics_raw) != 3
                                or topics_raw[0] != TRANSFER_TOPIC
                                or log.get("removed")
                                or str(log["address"]).lower() != asset.contract_address.lower()
                            ):
                                continue
                            if any(
                                len(t) != 66 or not t.startswith("0x") or t[2:26] != "0" * 24 for t in topics_raw[1:]
                            ):
                                continue
                            sender, recipient = ("0x" + t[-40:] for t in topics_raw[1:])
                            if surface.address.lower() not in (sender, recipient):
                                continue
                            number = int(str(log["blockNumber"]), 16)
                            index = int(str(log["logIndex"]), 16)
                            tx = str(log["transactionHash"]).lower()
                            data = str(log["data"]).lower()
                            block_hash_value = str(log["blockHash"]).lower()
                            if (
                                not start_block <= number <= end_block
                                or index < 0
                                or re.fullmatch(r"0x[0-9a-f]{64}", tx) is None
                                or re.fullmatch(r"0x[0-9a-f]{64}", data) is None
                                or re.fullmatch(r"0x[0-9a-f]{64}", block_hash_value) is None
                            ):
                                continue
                            int(tx, 16)
                            int(sender, 16)
                            int(recipient, 16)
                            amount = int(data, 16)
                            evidence_id = surface_bound_evidence_id(
                                evm_log_evidence_id(surface.chain_id, tx, index), surface
                            )
                            if evidence_id in seen:
                                continue
                            storage_key = f"{surface.project}:{surface.chain_id}:{evidence_id}"
                            persisted = self._completed_transfer_is_persisted(
                                existing_rows.get(storage_key),
                                existing_signatures.get(storage_key),
                                surface,
                                asset,
                                evidence_id=evidence_id,
                                topics=topics_raw,
                                data=data,
                                number=number,
                                index=index,
                                tx=tx,
                                block_hash=block_hash_value,
                                sender=sender,
                                recipient=recipient,
                                amount=amount,
                            )
                            if persisted is not None:
                                rows.append(as_observation(persisted))
                                seen.add(evidence_id)
                                continue
                            block = adapter.block(number)
                            if not _event_header_matches(block, number, block_hash_value):
                                unavailable.add("transfer_header_mismatch")
                                continue
                            receipt = adapter.transaction_receipt(tx)
                            if not receipt_matches_log(receipt, {**log, "topics": topics_raw, "data": data}):
                                unavailable.add("transfer_receipt_mismatch")
                                continue
                            receipt_endpoint = adapter.endpoint_identity
                            corroborations = adapter.corroborating_receipts(
                                tx, exclude=(log_endpoint, receipt_endpoint)
                            )
                            if len(corroborations) < 2 or not all(
                                receipt_matches_log(other, {**log, "topics": topics_raw, "data": data})
                                for _, other in corroborations
                            ):
                                unavailable.add("transfer_corroboration_unavailable")
                                continue
                            verified_at = self.clock.now().astimezone(UTC)
                            timestamp = datetime.fromtimestamp(int(str(block["timestamp"]), 16), tz=UTC)
                            incoming = recipient == surface.address.lower()
                            row = RawOnChainObservation(
                                project=surface.project,
                                chain_id=surface.chain_id,
                                provider=adapter.provider,
                                endpoint_identity=adapter.endpoint_identity,
                                block_number=number,
                                block_hash=block_hash_value,
                                block_timestamp=timestamp,
                                observed_address=surface.address,
                                acquisition_timestamp=log_acquired_at,
                                finality_status="finalized",
                                source_reference=surface.source_url,
                                evidence_id=evidence_id,
                                transaction_hash=tx,
                                log_index=index,
                                counterparty_address=sender if incoming else recipient,
                                asset_contract=asset.contract_address.lower(),
                                asset_symbol=asset.symbol,
                                raw_amount=str(amount),
                                decimals=asset.decimals,
                                normalized_amount=_amount(amount, asset.decimals),
                                direction="in" if incoming else "out",
                                event_type="erc20_transfer",
                                log_endpoint=log_endpoint,
                                receipt_endpoint=receipt_endpoint,
                                corroborating_endpoints=tuple(sorted(name for name, _ in corroborations)),
                                receipt_validation_policy=CORROBORATION_POLICY,
                                receipt_verified_at=verified_at,
                                log_topics=tuple(topics_raw),
                                log_data=data,
                            )
                            row = replace(row, receipt_log_digest=receipt_log_digest(row))
                            existing = existing_rows.get(f"{row.project}:{row.chain_id}:{row.evidence_id}")
                            if existing is not None and signature_id(row) in existing_signatures:
                                preserved = _preserved_signed_row(row, existing)
                                if preserved is not None:
                                    row = preserved
                                    verified_at = row.receipt_verified_at or verified_at
                            signed = sign_observation(
                                row, surface, self.evidence_signing_key, verification_timestamp=verified_at
                            )
                            rows.append(row)
                            signatures.append(signed)
                            seen.add(evidence_id)
                        except RpcAttemptBudgetExhausted:
                            unavailable.add("rpc_budget_exhausted")
                            budget_exhausted = True
                            break
                        except (
                            KeyError,
                            TypeError,
                            ValueError,
                            AttributeError,
                            OverflowError,
                            CapitalFlowEvidenceError,
                        ):
                            unavailable.add("transfer_evidence_signing_failed")
                            continue
                except RpcAttemptBudgetExhausted:
                    unavailable.add("rpc_budget_exhausted")
                    budget_exhausted = True
                    break
                except EVMProviderUnavailable:
                    unavailable.add("transfer_corroboration_unavailable")
                    continue
            if budget_exhausted:
                break
        return tuple(rows), tuple(signatures), tuple(sorted(unavailable))

    def _surface_swap_observations(
        self,
        surface: OnChainSurface,
        adapter: EVMJsonRpcAdapter,
        start_block: int,
        end_block: int,
        block_hash: str,
        end_timestamp: datetime,
    ) -> tuple[tuple[RawOnChainObservation, ...], tuple[dict[str, object], ...], tuple[str, ...]]:
        pools = tuple(
            pool_row
            for pool_row in self.config.dex_pools
            if pool_row.active and pool_row.chain_id == surface.chain_id and pool_row.project == surface.project
        )
        observations: list[RawOnChainObservation] = []
        signatures: list[dict[str, object]] = []
        unavailable: set[str] = set()
        for pool_row in pools:
            rows, signed, reasons = self._swap_observations(
                pool_row,
                adapter,
                start_block=start_block,
                end_block=end_block,
                block_hash=block_hash,
                end_timestamp=end_timestamp,
            )
            observations.extend(rows)
            signatures.extend(signed)
            unavailable.update(reasons)
        return tuple(observations), tuple(signatures), tuple(sorted(unavailable))

    def _swap_observations(
        self,
        pool_row: DexPoolConfig,
        adapter: EVMJsonRpcAdapter,
        *,
        start_block: int,
        end_block: int,
        block_hash: str,
        end_timestamp: datetime,
    ) -> tuple[tuple[RawOnChainObservation, ...], tuple[dict[str, object], ...], tuple[str, ...]]:
        chain = next((item for item in self.config.chains if item.chain_id == pool_row.chain_id), None)
        budget = chain.swap_rpc_budget if chain else DEFAULT_SWAP_RPC_REQUESTS
        if budget < MIN_SWAP_RPC_BUDGET:
            return (), (), ("swap_rpc_budget_exhausted",)
        if self.evidence_signing_key is None:
            return (), (), ("evidence_signing_key",)
        with adapter.request_budget(budget):
            return self._collect_swap_observations(
                pool_row,
                adapter,
                start_block=start_block,
                end_block=end_block,
            )

    def _collect_swap_observations(
        self,
        pool_row: DexPoolConfig,
        adapter: EVMJsonRpcAdapter,
        *,
        start_block: int,
        end_block: int,
    ) -> tuple[tuple[RawOnChainObservation, ...], tuple[dict[str, object], ...], tuple[str, ...]]:
        unavailable: set[str] = set()
        try:
            identity_error = verify_pool_identity(pool_row, adapter, end_block)
        except RpcAttemptBudgetExhausted:
            return (), (), ("swap_rpc_budget_exhausted",)
        except (EVMProviderUnavailable, ValueError, TypeError):
            return (), (), ("pool_identity_unavailable",)
        if identity_error is not None:
            return (), (), (identity_error,)
        topic = V2_SWAP_TOPIC if pool_row.version == "v2" else V3_SWAP_TOPIC if pool_row.version == "v3" else None
        if topic is None:
            return (), (), ("unsupported_dex_schema",)
        try:
            logs = adapter.logs(address=pool_row.address, from_block=start_block, to_block=end_block, topics=(topic,))
            log_endpoint = adapter.endpoint_identity
        except RpcAttemptBudgetExhausted:
            return (), (), ("swap_rpc_budget_exhausted",)
        except EVMProviderUnavailable:
            return (), (), ("swap_log_provider_unavailable",)
        existing_rows = {
            f"{row.get('project')}:{row.get('chain_id')}:{row.get('evidence_id')}": row for row in self.repository.raw()
        }
        existing_signatures = {str(row["signature_id"]): row for row in self.repository.evidence_signatures()}
        observations: list[RawOnChainObservation] = []
        signatures: list[dict[str, object]] = []
        seen: set[str] = set()
        surface = pool_row.as_surface()
        for log in logs:
            try:
                swap_start_used = adapter.request_meter.used if adapter.request_meter is not None else 0
                if log.get("removed") or str(log.get("address", "")).lower() != pool_row.address:
                    continue
                topics_raw = tuple(str(item).lower() for item in log["topics"])
                decoded = decode_swap_log(pool_row, {**log, "topics": topics_raw})
                if decoded.status != "AVAILABLE" or decoded.sender is None or decoded.recipient is None:
                    continue
                number = int(str(log["blockNumber"]), 16)
                index = int(str(log["logIndex"]), 16)
                tx = str(log["transactionHash"]).lower()
                block_hash_value = str(log["blockHash"]).lower()
                data = str(log["data"]).lower()
                if (
                    not start_block <= number <= end_block
                    or index < 0
                    or re.fullmatch(r"0x[0-9a-f]{64}", tx) is None
                    or topics_raw[0] != topic
                ):
                    continue
                evidence_id = evm_log_evidence_id(pool_row.chain_id, tx, index)
                if evidence_id in seen:
                    continue
                storage_key = f"{pool_row.project}:{pool_row.chain_id}:{evidence_id}"
                if self._completed_swap_is_persisted(
                    existing_rows.get(storage_key),
                    existing_signatures.get(storage_key),
                    pool_row,
                    evidence_id=evidence_id,
                    topic=topic,
                    topics=topics_raw,
                    data=data,
                    number=number,
                    index=index,
                    tx=tx,
                    block_hash=block_hash_value,
                ):
                    seen.add(evidence_id)
                    continue
                block = adapter.block(number)
                if not _event_header_matches(block, number, block_hash_value):
                    unavailable.add("swap_header_mismatch")
                    continue
                block_timestamp = datetime.fromtimestamp(int(str(block["timestamp"]), 16), tz=UTC)
                receipt = adapter.transaction_receipt(tx)
                receipt_endpoint = adapter.endpoint_identity
                if not receipt_matches_log(receipt, {**log, "topics": topics_raw, "data": data}):
                    unavailable.add("swap_receipt_mismatch")
                    continue
                receipt_from = str(receipt.get("from", "")).lower()
                if _ADDRESS_PATTERN.fullmatch(receipt_from) is None:
                    continue
                wallet_code = adapter.code(receipt_from, number)
                code_endpoint = adapter.endpoint_identity
                corroborations = adapter.corroborating_receipts(
                    tx, exclude=(log_endpoint, receipt_endpoint, code_endpoint), max_results=2
                )
                corroboration_log = {**log, "topics": topics_raw, "data": data}
                if len(corroborations) < 2 or not all(
                    receipt_matches_log(other, corroboration_log) for _, other in corroborations
                ):
                    unavailable.add("swap_corroboration_unavailable")
                    continue
                sender_agrees = all(_receipt_sender_agrees(other, receipt) for _, other in corroborations)
                excluded = {pool_row.address, *pool_row.routers}
                ambiguous = any(
                    _receipt_swap_count(candidate) > 1
                    for candidate in (receipt, *(other for _, other in corroborations))
                )
                attributable = (
                    wallet_code == "0x"
                    and receipt_from not in excluded
                    and str(receipt.get("status", "")).lower() == "0x1"
                    and str(decoded.recipient).lower() == receipt_from
                    and sender_agrees
                    and not ambiguous
                )
                target_amount = decoded.amount_out if decoded.trade_direction == "buy" else decoded.amount_in
                target_raw = decoded.raw_amount_out if decoded.trade_direction == "buy" else decoded.raw_amount_in
                acquired_at = self.clock.now().astimezone(UTC)
                row = RawOnChainObservation(
                    project=pool_row.project,
                    chain_id=pool_row.chain_id,
                    provider=adapter.provider,
                    endpoint_identity=log_endpoint,
                    block_number=number,
                    block_hash=block_hash_value,
                    block_timestamp=block_timestamp,
                    observed_address=pool_row.address,
                    acquisition_timestamp=acquired_at,
                    finality_status="finalized",
                    source_reference=pool_row.source_url,
                    evidence_id=evidence_id,
                    transaction_hash=tx,
                    log_index=index,
                    counterparty_address=decoded.sender,
                    asset_contract=pool_row.target_asset,
                    asset_symbol=pool_row.target_asset_symbol,
                    raw_amount=str(target_raw),
                    decimals=(
                        pool_row.token0_decimals
                        if pool_row.target_asset == pool_row.token0
                        else pool_row.token1_decimals
                    ),
                    normalized_amount=target_amount,
                    direction="unknown",
                    event_type="dex_swap",
                    log_endpoint=log_endpoint,
                    receipt_endpoint=receipt_endpoint,
                    corroborating_endpoints=tuple(name for name, _ in corroborations),
                    receipt_validation_policy=CORROBORATION_POLICY,
                    receipt_verified_at=acquired_at,
                    log_address=pool_row.address,
                    swap_pool_id=pool_row.pool_id,
                    swap_dex=pool_row.dex,
                    swap_version=pool_row.version,
                    swap_event_topic=topic,
                    token_in_contract=decoded.token_in,
                    token_out_contract=decoded.token_out,
                    token_in_raw_amount=str(decoded.raw_amount_in),
                    token_out_raw_amount=str(decoded.raw_amount_out),
                    token_in_amount=decoded.amount_in,
                    token_out_amount=decoded.amount_out,
                    target_asset_contract=pool_row.target_asset,
                    trade_direction=decoded.trade_direction,
                    attributed_wallet=receipt_from if attributable else None,
                    attribution_status="AVAILABLE" if attributable else "UNAVAILABLE",
                    attribution_reason=(
                        None
                        if attributable
                        else (
                            "multi_hop_ambiguous_swap"
                            if ambiguous
                            else (
                                "contradictory_receipt_sender"
                                if not sender_agrees
                                else "wallet_ownership_or_contract_attribution_unavailable"
                            )
                        )
                    ),
                    receipt_from=receipt_from,
                    receipt_status=str(receipt.get("status", "")).lower(),
                    wallet_code=wallet_code if attributable else None,
                    swap_status="AMBIGUOUS" if ambiguous else "AVAILABLE",
                    rpc_request_count=(
                        adapter.request_meter.used - swap_start_used if adapter.request_meter is not None else 0
                    ),
                    log_topics=topics_raw,
                    log_data=data,
                )
                row = replace(row, receipt_log_digest=receipt_log_digest(row))
                existing = existing_rows.get(f"{row.project}:{row.chain_id}:{row.evidence_id}")
                if existing is not None and signature_id(row) in existing_signatures:
                    preserved = _preserved_signed_row(row, existing)
                    if preserved is not None:
                        row = preserved
                signed = sign_observation(row, surface, self.evidence_signing_key)
                observations.append(row)
                signatures.append(signed)
                seen.add(evidence_id)
            except RpcAttemptBudgetExhausted:
                unavailable.add("swap_rpc_budget_exhausted")
                break
            except EVMProviderUnavailable:
                unavailable.add("swap_evidence_signing_failed")
                continue
            except (
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
                OverflowError,
                CapitalFlowEvidenceError,
            ):
                unavailable.add("swap_evidence_signing_failed")
                continue
        return tuple(observations), tuple(signatures), tuple(sorted(unavailable))

    def _completed_swap_is_persisted(
        self,
        existing: Mapping[str, object] | None,
        signature: Mapping[str, object] | None,
        pool_row: DexPoolConfig,
        *,
        evidence_id: str,
        topic: str,
        topics: tuple[str, ...],
        data: str,
        number: int,
        index: int,
        tx: str,
        block_hash: str,
    ) -> bool:
        """Skip only an exact signed completed log, so bounded retries reach later events."""
        if existing is None or signature is None:
            return False
        try:
            expected_digest = receipt_log_digest(
                {
                    "log_address": pool_row.address,
                    "log_topics": list(topics),
                    "log_data": data,
                    "transaction_hash": tx,
                    "log_index": index,
                    "block_number": number,
                    "block_hash": block_hash,
                }
            )
            identity_matches = (
                str(existing.get("event_type", "")).lower() == "dex_swap"
                and str(existing.get("finality_status", "")).lower() == "finalized"
                and str(existing.get("observed_address", "")).lower() == pool_row.address
                and str(existing.get("swap_pool_id", "")) == pool_row.pool_id
                and str(existing.get("swap_version", "")).lower() == pool_row.version.lower()
                and str(existing.get("swap_event_topic", "")).lower() == topic
                and str(existing.get("transaction_hash", "")).lower() == tx
                and int(str(existing.get("block_number", -1))) == number
                and str(existing.get("block_hash", "")).lower() == block_hash
                and int(str(existing.get("log_index", -1))) == index
                and tuple(str(item).lower() for item in (existing.get("log_topics") or ())) == topics
                and str(existing.get("log_data", "")).lower() == data
                and str(existing.get("receipt_log_digest", "")) == expected_digest
            )
        except (CapitalFlowEvidenceError, KeyError, TypeError, ValueError, OverflowError):
            return False
        return identity_matches and str(signature.get("signature_id", "")) == (
            f"{pool_row.project}:{pool_row.chain_id}:{evidence_id}"
        )

    def _completed_transfer_is_persisted(
        self,
        existing: Mapping[str, object] | None,
        signature: Mapping[str, object] | None,
        surface: OnChainSurface,
        asset: AssetConfig,
        *,
        evidence_id: str,
        topics: list[str],
        data: str,
        number: int,
        index: int,
        tx: str,
        block_hash: str,
        sender: str,
        recipient: str,
        amount: int,
    ) -> Mapping[str, object] | None:
        """Return only an exact signed completed transfer, so bounded retries reach later logs."""
        if existing is None or signature is None:
            return None
        contract = str(asset.contract_address or "").lower()
        try:
            expected_digest = receipt_log_digest(
                {
                    "asset_contract": contract,
                    "log_topics": topics,
                    "log_data": data,
                    "transaction_hash": tx,
                    "log_index": index,
                    "block_number": number,
                    "block_hash": block_hash,
                }
            )
            if not has_independent_corroboration(as_observation(existing)):
                return None
            incoming = recipient == surface.address.lower()
            identity_matches = (
                str(existing.get("event_type", "")).lower() == "erc20_transfer"
                and str(existing.get("finality_status", "")).lower() == "finalized"
                and str(existing.get("observed_address", "")).lower() == surface.address
                and str(existing.get("asset_contract", "")).lower() == contract
                and str(existing.get("asset_symbol", "")).lower() == asset.symbol.lower()
                and int(str(existing.get("decimals", -1))) == asset.decimals
                and str(existing.get("transaction_hash", "")).lower() == tx
                and int(str(existing.get("block_number", -1))) == number
                and str(existing.get("block_hash", "")).lower() == block_hash
                and int(str(existing.get("log_index", -1))) == index
                and tuple(str(item).lower() for item in (existing.get("log_topics") or ())) == tuple(topics)
                and str(existing.get("log_data", "")).lower() == data
                and str(existing.get("raw_amount", "")) == str(amount)
                and str(existing.get("direction", "")).lower() == ("in" if incoming else "out")
                and str(existing.get("counterparty_address", "")).lower() == (sender if incoming else recipient)
                and str(existing.get("receipt_log_digest", "")) == expected_digest
            )
        except (CapitalFlowEvidenceError, KeyError, TypeError, ValueError, OverflowError):
            return None
        if not identity_matches or str(signature.get("signature_id", "")) != (
            f"{surface.project}:{surface.chain_id}:{evidence_id}"
        ):
            return None
        return existing

    def _block_window(self, chain_id: int, window: str) -> int:
        chain = next((item for item in self.config.chains if item.chain_id == chain_id), None)
        max_range = chain.max_block_range if chain else 5000
        if window == "1h":
            return min(300, max_range)
        if window == "7d":
            return max_range
        if window == "30d":
            return max_range
        return min(7200, max_range)


def normalize_flows(
    observations: tuple[RawOnChainObservation, ...],
    surfaces: tuple[OnChainSurface, ...],
    *,
    project_token_contracts: tuple[str, ...] = (),
) -> tuple[CapitalFlowRecord, ...]:
    surface_addresses = {surface.address.lower() for surface in surfaces}
    project_token_set = {token.lower() for token in project_token_contracts}
    rows = []
    for observation in observations:
        category = _category(observation, surface_addresses, project_token_set)
        native_amount = observation.normalized_amount
        rows.append(
            CapitalFlowRecord(
                flow_id=identity(
                    "capital-flow",
                    {
                        "raw": observation.evidence_id,
                        "category": category,
                    },
                ),
                project=observation.project,
                chain_id=observation.chain_id,
                category=category,
                asset_contract=observation.asset_contract,
                asset_symbol=observation.asset_symbol,
                native_amount=native_amount,
                usd_value=None,
                usd_valuation_status="unavailable",
                direction=observation.direction,
                raw_evidence_ids=(observation.evidence_id,),
                block_number=observation.block_number,
                block_timestamp=observation.block_timestamp,
                confidence=0.7 if category == "unknown_flow" else 0.9,
                unavailable_fields=("usd_value",),
            )
        )
    return tuple(rows)


def snapshot_from_flows(
    surface: OnChainSurface,
    window: str,
    start_block: int,
    end_block: int,
    flows: tuple[CapitalFlowRecord, ...],
    observations: tuple[RawOnChainObservation, ...],
    end_timestamp: datetime,
) -> CapitalFlowSnapshot:
    gross_inflow = _sum(
        flows, ("external_inflow", "treasury_inflow", "bridge_inflow", "fee_revenue", "protocol_revenue")
    )
    gross_outflow = _sum(flows, ("external_outflow", "treasury_outflow", "bridge_outflow"))
    return CapitalFlowSnapshot(
        snapshot_id=identity(
            "capital-flow-snapshot",
            {"project": surface.project, "chain_id": surface.chain_id, "window": window, "end": end_block},
        ),
        project=surface.project,
        chain_id=surface.chain_id,
        window=window,
        start_block=start_block,
        end_block=end_block,
        start_timestamp=end_timestamp - timedelta(days=1),
        end_timestamp=end_timestamp,
        gross_inflow=gross_inflow,
        gross_outflow=gross_outflow,
        net_external_flow=gross_inflow - gross_outflow,
        liquidity_added=_sum(flows, ("liquidity_added",)),
        liquidity_removed=_sum(flows, ("liquidity_removed",)),
        deposits=_sum(flows, ("staking_deposit", "vault_deposit")),
        withdrawals=_sum(flows, ("staking_withdrawal", "vault_withdrawal")),
        bridge_inflow=_sum(flows, ("bridge_inflow",)),
        bridge_outflow=_sum(flows, ("bridge_outflow",)),
        fees_revenue=_sum(flows, ("fee_revenue", "protocol_revenue")),
        treasury_flows=_sum(flows, ("treasury_inflow",)) - _sum(flows, ("treasury_outflow",)),
        native_token_movement=_sum(flows, ("token_mint", "token_burn")),
        unavailable_fields=(
            ("usd_value", "point_in_time_price") if flows else ("flows", "usd_value", "point_in_time_price")
        ),
        evidence_ids=tuple(observation.evidence_id for observation in observations),
        confidence=0.8 if observations else 0.0,
        freshness=1.0,
        completeness=0.7 if observations else 0.0,
        status="live",
    )


def _category(
    observation: RawOnChainObservation,
    surface_addresses: set[str],
    project_token_contracts: set[str],
) -> FlowCategory:
    counterparty = (observation.counterparty_address or "").lower()
    asset = (observation.asset_contract or "").lower()
    if observation.event_type == "native_balance":
        return "unknown_flow"
    if counterparty in surface_addresses:
        return "internal_transfer"
    if observation.direction == "mint" or (counterparty == ZERO_ADDRESS and observation.direction == "in"):
        return "token_mint" if asset in project_token_contracts else "unknown_flow"
    if observation.direction == "burn" or (counterparty == ZERO_ADDRESS and observation.direction == "out"):
        return "token_burn" if asset in project_token_contracts else "unknown_flow"
    if observation.direction == "in":
        return "external_inflow"
    if observation.direction == "out":
        return "external_outflow"
    return "unknown_flow"


def _sum(flows: tuple[CapitalFlowRecord, ...], categories: tuple[str, ...]) -> Decimal:
    total = Decimal("0")
    for flow in flows:
        if flow.category in categories and flow.native_amount is not None:
            total += flow.native_amount
    return total


def _amount(raw: int, decimals: int) -> Decimal:
    with localcontext() as context:
        context.prec = max(len(str(raw)) + decimals + 1, 28)
        return Decimal(raw).scaleb(-decimals)


def _preserved_signed_row(row: RawOnChainObservation, existing: Mapping[str, object]) -> RawOnChainObservation | None:
    try:
        previous = as_observation(existing)
    except (
        AttributeError,
        CapitalFlowEvidenceError,
        InvalidOperation,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
    ):
        return None
    if previous.event_type == "erc20_transfer" and not has_independent_corroboration(previous):
        return None
    current_value = dict(observation_comparison_value(row))
    previous_value = dict(observation_comparison_value(previous))
    # Reacquisition may use another healthy RPC endpoint and different
    # corroborators. None of that may mutate the first immutable signed proof.
    # Every event/content field (including receipt digest, amount, block and
    # observed surface) must still match before the old pair can be reused.
    for value in (current_value, previous_value):
        for acquisition_field in (
            "acquisition_timestamp",
            "receipt_verified_at",
            "rpc_request_count",
            "log_endpoint",
            "receipt_endpoint",
            "corroborating_endpoints",
        ):
            value.pop(acquisition_field, None)
    if current_value != previous_value:
        return None
    return previous


def _receipt_sender_agrees(candidate: Mapping[str, object], primary: Mapping[str, object]) -> bool:
    """Every receipt field that drives wallet attribution must agree across independent endpoints."""
    sender = str(candidate.get("from", "")).lower()
    return (
        _ADDRESS_PATTERN.fullmatch(sender) is not None
        and sender == str(primary.get("from", "")).lower()
        and str(candidate.get("status", "")).lower() == str(primary.get("status", "")).lower()
    )


def _receipt_swap_count(receipt: Mapping[str, object]) -> int:
    entries = receipt.get("logs")
    if not isinstance(entries, list):
        return 0
    topics = {V2_SWAP_TOPIC, V3_SWAP_TOPIC}
    count = 0
    for entry in entries:
        entry_topics = entry.get("topics") if isinstance(entry, dict) else None
        if isinstance(entry_topics, (list, tuple)) and entry_topics and str(entry_topics[0]).lower() in topics:
            count += 1
    return count


def _event_header_matches(header: Mapping[str, object], number: int, block_hash: str) -> bool:
    supplied_number = _receipt_log_position(header.get("number"))
    supplied_hash = str(header.get("hash", "")).lower()
    return (
        supplied_number == number
        and re.fullmatch(r"0x[0-9a-f]{64}", supplied_hash) is not None
        and supplied_hash == block_hash
    )


def _receipt_log_position(value: object) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"0x[0-9a-f]+", value.lower()) is not None:
        return int(value, 16)
    return None


def receipt_matches_log(receipt: dict[str, object], log: dict[str, object]) -> bool:
    keys = ("address", "topics", "data", "transactionHash", "logIndex", "blockNumber", "blockHash")
    entries = receipt.get("logs")
    position = _receipt_log_position(log.get("logIndex"))
    if (
        str(receipt.get("status", "")).lower() != "0x1"
        or position is None
        or not isinstance(entries, list)
        or any(
            key not in receipt or key not in log or _receipt_value(receipt[key]) != _receipt_value(log[key])
            for key in ("transactionHash", "blockNumber", "blockHash")
        )
    ):
        return False

    indexed: dict[int, dict[str, object]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return False
        index = _receipt_log_position(entry.get("logIndex"))
        if index is None or index in indexed:
            return False
        indexed[index] = entry
    match = indexed.get(position)
    return (
        match is not None
        and match.get("removed", False) is False
        and all(key in match and key in log and _receipt_value(match[key]) == _receipt_value(log[key]) for key in keys)
    )


def _receipt_value(value: object) -> object:
    if isinstance(value, list):
        return tuple(_receipt_value(item) for item in value)
    if isinstance(value, str) and value.startswith("0x"):
        return value.lower()
    return value


def evm_log_evidence_id(chain_id: int, transaction_hash: str, log_index: int) -> str:
    return identity(
        "onchain-evm-log",
        {
            "chain_id": chain_id,
            "transaction_hash": transaction_hash.lower(),
            "log_index": log_index,
        },
    )


def surface_bound_evidence_id(log_evidence_id: str, surface: OnChainSurface) -> str:
    """Bind one shared EVM log to the surface that actually acquired it.

    A transfer between two configured surfaces of the same project produces the
    same transaction/log pair for both acquisition passes. Their signed payloads
    legitimately differ (surface, direction, counterparty), so they must carry
    distinct storage and signature identities instead of overwriting one another
    or raising a false signature conflict.
    """
    return identity(
        "onchain-surface-bound-evidence",
        {
            "log_evidence_id": log_evidence_id,
            "surface_evidence_id": surface.evidence_id,
            "surface_address": surface.address.lower(),
        },
    )


def _unavailable_snapshot(
    surface: OnChainSurface,
    status: str,
    unavailable_fields: tuple[str, ...],
) -> CapitalFlowSnapshot:
    return CapitalFlowSnapshot(
        snapshot_id=identity(
            "capital-flow-snapshot-unavailable",
            {"project": surface.project, "chain_id": surface.chain_id, "status": status},
        ),
        project=surface.project,
        chain_id=surface.chain_id,
        window="24h",
        start_block=None,
        end_block=None,
        start_timestamp=None,
        end_timestamp=None,
        gross_inflow=Decimal("0"),
        gross_outflow=Decimal("0"),
        net_external_flow=Decimal("0"),
        liquidity_added=Decimal("0"),
        liquidity_removed=Decimal("0"),
        deposits=Decimal("0"),
        withdrawals=Decimal("0"),
        bridge_inflow=Decimal("0"),
        bridge_outflow=Decimal("0"),
        fees_revenue=Decimal("0"),
        treasury_flows=Decimal("0"),
        native_token_movement=Decimal("0"),
        unavailable_fields=unavailable_fields,
        evidence_ids=(surface.evidence_id,),
        confidence=0.0,
        freshness=0.0,
        completeness=0.0,
        status=status,
    )
