"""Minimal executable PR #788 surface variant for Issue #575 preventive tests.

This fixture does not contain a copied product tree. It imports the candidate's
canonical modules and adds only the PR #788-era surfaces the regressions need:
bounded discovery scans, network-observation retention, and signed onchain
evidence identities. The overlay descriptor selects this variant; the overlay
directory itself supplies no executable code and is never imported.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

_TRUST_FILE_ENV = "HUNTER_CAPITAL_FLOW_EVIDENCE_TRUST_FILE"
_APPLIED = False
_ORIGINALS: dict[str, Any] = {}


@dataclass(frozen=True)
class _ScanBudget:
    max_requests: int = 8
    min_interval_seconds: float = 0.0


@dataclass(frozen=True)
class _ScanResult:
    candidates: tuple[Any, ...]
    state: dict[str, Any]
    status: str
    requests: int
    network_ids: tuple[str, ...]
    observed_at: str


class _RequestMeter:
    def __init__(self, budget: _ScanBudget) -> None:
        self.budget = budget
        self.count = 0
        self._last: float | None = None

    def consume(self, sleeper: Callable[[float], None] = time.sleep) -> None:
        if self.count >= max(1, self.budget.max_requests):
            raise RuntimeError("variant request budget exhausted")
        if self.budget.min_interval_seconds > 0 and self._last is not None:
            remaining = self.budget.min_interval_seconds - (time.monotonic() - self._last)
            if remaining > 0:
                sleeper(remaining)
        self._last = time.monotonic()
        self.count += 1


def _dataclass_subclass(base: type, name: str, **fields: Any) -> type:
    from dataclasses import field as dc_field
    from dataclasses import make_dataclass

    annotations: dict[str, Any] = {}
    namespace: dict[str, Any] = {"__module__": base.__module__}
    for key, value in fields.items():
        annotations[key] = type(value)
        namespace[key] = dc_field(default=value)
    # make_dataclass requires field names as well as their annotations; an empty
    # field list silently discards the annotations stored in namespace and makes
    # every override look like an unannotated dataclass field. Frozen bases also
    # require a frozen subclass, or dataclass inheritance itself fails.
    params = getattr(base, "__dataclass_params__", None)
    return make_dataclass(
        name,
        list(fields),
        bases=(base,),
        namespace={"__annotations__": annotations, **namespace},
        frozen=bool(getattr(params, "frozen", False)),
    )


def _read_jsonl(path: Path) -> tuple[dict[str, Any], ...]:
    if not path.exists():
        return ()
    return tuple(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())


def _apply_discovery() -> None:
    from hunter.discovery import configuration as config_module
    from hunter.discovery import engine as engine_module
    from hunter.discovery import providers as provider_module
    from hunter.discovery import repository as repository_module
    from hunter.discovery.models import DiscoveryRun
    from hunter.execution.identity import identity

    config_module.DiscoveryProviderConfig = _dataclass_subclass(  # type: ignore[misc]
        config_module.DiscoveryProviderConfig,
        "VariantDiscoveryProviderConfig",
        max_requests_per_cycle=8,
        min_interval_seconds=0.0,
    )
    config_module.DiscoveryConfig = _dataclass_subclass(  # type: ignore[misc]
        config_module.DiscoveryConfig,
        "VariantDiscoveryConfig",
        capacity_inventory_path="configs/discovery_capacity.yaml",
        discovery_mode="incremental",
    )

    _ORIGINALS["coingecko_discover"] = provider_module.CoinGeckoDiscoveryProvider.discover
    _ORIGINALS["sync_provider"] = engine_module.CandidateDiscoveryEngine.sync_provider

    def coingecko_discover(self: Any, *, limit: int) -> tuple[Any, ...]:
        original = _ORIGINALS["coingecko_discover"]
        budget = getattr(self, "_variant_budget", None)
        if budget is None:
            return original(self, limit=limit)
        meter = _RequestMeter(budget)
        original_get = type(self)._get

        def metered_get(instance: Any, path: str, params: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
            meter.consume()
            return original_get(instance, path, params, *args, **kwargs)

        type(self)._get = metered_get
        try:
            return original(self, limit=limit)
        finally:
            type(self)._get = original_get

    provider_module.CoinGeckoDiscoveryProvider.discover = coingecko_discover  # type: ignore[misc]

    def gecko_discover_scan(
        self: Any,
        *,
        state: dict[str, Any],
        budget: _ScanBudget,
        observed_at: str,
        max_candidates: int | None,
    ) -> _ScanResult:
        meter = _RequestMeter(budget)
        network_ids: list[str] = []
        page = 1
        while True:
            payload = self._get("/networks", {"page": page}, meter)
            if not isinstance(payload, dict):
                raise RuntimeError("variant network catalogue response is malformed")
            rows = payload.get("data")
            if not isinstance(rows, list):
                raise RuntimeError("variant network catalogue has no rows")
            network_ids.extend(str(item.get("id")) for item in rows if isinstance(item, dict) and item.get("id"))
            links = payload.get("links")
            if not isinstance(links, dict) or not links.get("next"):
                break
            page += 1
            if page > meter.budget.max_requests:
                raise RuntimeError("variant network catalogue budget exhausted")

        candidates: list[Any] = []
        observations: list[dict[str, Any]] = []
        for network in network_ids:
            payload = self._get(f"/networks/{network}/pools", {"page": 1}, meter)
            if not isinstance(payload, dict):
                raise RuntimeError("variant network pool response is malformed")
            observations.append({"network_id": network, "observed_at": observed_at})
            pool_index = provider_module._geckoterminal_pool_index(payload.get("data"))
            included = payload.get("included")
            if not isinstance(included, list):
                continue
            for item in included:
                if not isinstance(item, dict) or item.get("type") not in {"token", "tokens"}:
                    continue
                attributes = item.get("attributes")
                if not isinstance(attributes, dict):
                    continue
                token_id = str(item.get("id") or "").strip()
                name = str(attributes.get("name") or "").strip()
                network_id = provider_module._geckoterminal_network(token_id, item.get("relationships"))
                address = provider_module.normalize_contract_address(attributes.get("address"), network_id or "")
                if not token_id or not name or not address or not network_id:
                    continue
                metadata = pool_index.get(token_id, {})
                candidates.append(
                    provider_module.DiscoveredCandidate(
                        provider=self.name,
                        provider_id=token_id,
                        slug=provider_module.contract_slug(network_id, address),
                        name=name,
                        symbol=str(attributes.get("symbol") or "").upper() or None,
                        sector=str(metadata.get("dex")) if metadata.get("dex") else "dex_liquidity",
                        primary_chain=network_id,
                        candidate_type="token",
                        source_url=f"https://example.invalid/{network_id}/{address}",
                        metadata={"chain": network_id, "contract_address": address},
                    )
                )
                if max_candidates is not None and len(candidates) >= max_candidates:
                    break
            if max_candidates is not None and len(candidates) >= max_candidates:
                break
        return _ScanResult(
            candidates=tuple(candidates),
            state={"network_ids": tuple(network_ids), "page": page},
            status="succeeded",
            requests=meter.count,
            network_ids=tuple(network_ids),
            observed_at=observed_at,
        )

    provider_module.GeckoTerminalDiscoveryProvider.discover_scan = gecko_discover_scan  # type: ignore[attr-defined]

    def repository_network_observations(self: Any) -> tuple[dict[str, Any], ...]:
        return tuple(getattr(self, "_variant_network_observations", ()))

    repository_module.CandidateRegistryRepository.network_observations = repository_network_observations  # type: ignore[attr-defined]

    def sync_provider(self: Any, provider: str, *, limit: int | None = None) -> DiscoveryRun:
        if provider not in self.providers:
            return _ORIGINALS["sync_provider"](self, provider, limit=limit)
        source = self.providers[provider]
        configuration = self.config.provider(provider)
        max_requests = getattr(configuration, "max_requests_per_cycle", 8)
        min_interval = getattr(configuration, "min_interval_seconds", 0.0)
        budget = _ScanBudget(max_requests=max_requests, min_interval_seconds=float(min_interval))
        if isinstance(source, provider_module.GeckoTerminalDiscoveryProvider):
            result = source.discover_scan(
                state={},
                budget=budget,
                observed_at=datetime.now(UTC).isoformat(),
                max_candidates=limit,
            )
            observations = list(getattr(self.repository, "_variant_network_observations", ()))
            for network in result.network_ids:
                observations.append({"network_id": network, "observed_at": result.observed_at})
            self.repository._variant_network_observations = tuple(observations)
            raw_candidates = result.candidates
            return _finish_provider_sync(self, provider, raw_candidates)
        if isinstance(source, provider_module.CoinGeckoDiscoveryProvider):
            # The product provider is a frozen dataclass, so normal instance
            # assignment cannot carry the per-sync budget into its discover hook.
            object.__setattr__(source, "_variant_budget", budget)
            allowance = max(1, max_requests) * max(1, getattr(source, "per_page", 250))
            effective = min(limit or allowance, allowance)
            try:
                return _ORIGINALS["sync_provider"](self, provider, limit=effective)
            finally:
                object.__delattr__(source, "_variant_budget")
        return _ORIGINALS["sync_provider"](self, provider, limit=limit)

    def _finish_provider_sync(self: Any, provider: str, raw_candidates: tuple[Any, ...]) -> DiscoveryRun:
        started = datetime.now(UTC)
        candidates = tuple(self._provider_candidate(item, observed_at=started) for item in raw_candidates)
        created, updated = self.repository.upsert_many(candidates)
        finished = datetime.now(UTC)
        run = DiscoveryRun(
            run_id=identity("candidate-discovery-run", {"provider": provider, "started_at": started}),
            provider=provider,
            started_at=started,
            finished_at=finished,
            candidates_seen=len(candidates),
            candidates_created=created,
            candidates_updated=updated,
            status="succeeded",
            message=f"variant synced {len(candidates)} candidates",
        )
        self.repository.save_run(run)
        self.repository.save_checkpoint(provider, str(len(candidates)), run.status)
        return run

    engine_module.CandidateDiscoveryEngine.sync_provider = sync_provider  # type: ignore[misc]


def _evidence_module() -> ModuleType:
    module = ModuleType("hunter.onchain.evidence")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

    from hunter.automation.issue_agent_state import public_key_id

    module.TRUST_FILE_ENV = _TRUST_FILE_ENV
    module.EVIDENCE_SIGNING_DOMAIN = "hunter-capital-flow-evidence-v1"
    module.TRUST_SCHEMA_VERSION = "hunter-capital-flow-evidence-trust-v1"

    def write_signing_key(path: str | Path, private_key: Ed25519PrivateKey) -> None:
        raw = private_key.private_bytes(
            encoding=Encoding.Raw,
            format=PrivateFormat.Raw,
            encryption_algorithm=NoEncryption(),
        )
        Path(path).write_text(raw.hex() + "\n", encoding="utf-8")

    def write_trust_document(path: str | Path, private_key: Ed25519PrivateKey) -> None:
        public: Ed25519PublicKey = private_key.public_key()
        raw_key = public.public_bytes(encoding=Encoding.Raw, format=PublicFormat.Raw)
        document = {
            "schema_version": module.TRUST_SCHEMA_VERSION,
            "domain": module.EVIDENCE_SIGNING_DOMAIN,
            "public_keys": {public_key_id(public): raw_key.hex()},
        }
        Path(path).write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8")

    module.write_signing_key = write_signing_key
    module.write_trust_document = write_trust_document
    return module


def _apply_onchain() -> None:
    from hunter.execution.identity import identity
    from hunter.onchain import configuration as config_module
    from hunter.onchain import engine as engine_module
    from hunter.onchain import repository as repository_module

    config_module.OnChainConfig = _dataclass_subclass(  # type: ignore[misc]
        config_module.OnChainConfig, "VariantOnChainConfig", dex_pools=()
    )
    sys.modules.setdefault("hunter.onchain.evidence", _evidence_module())

    _ORIGINALS["onchain_init"] = engine_module.CapitalFlowEngine.__init__
    _ORIGINALS["onchain_sync"] = engine_module.CapitalFlowEngine.sync

    def engine_init(
        self: Any,
        config: Any = None,
        repository: Any = None,
        adapters: Any = None,
        *,
        evidence_signing_key: Any = None,
        clock: Any = None,
    ) -> None:
        _ORIGINALS["onchain_init"](self, config, repository, adapters)
        self.evidence_signing_key = evidence_signing_key
        self.clock = clock

    def engine_sync(self: Any, project: str | None = None) -> tuple[Any, ...]:
        snapshots = _ORIGINALS["onchain_sync"](self, project)
        repository = self.repository
        rows: list[dict[str, Any]] = []
        for observation in repository.raw():
            evidence_id = str(observation.get("evidence_id") or "")
            if not evidence_id:
                continue
            payload = {
                "evidence_id": evidence_id,
                "project": str(observation.get("project") or ""),
                "chain_id": observation.get("chain_id"),
                "surface": str(observation.get("surface_address") or observation.get("address") or ""),
            }
            rows.append(
                {
                    "signature_id": identity("variant-capital-flow-evidence", payload),
                    "surface_evidence_id": evidence_id,
                    "signed_at": datetime.now(UTC).isoformat(),
                }
            )
        path = Path(repository.root) / "evidence_signatures.jsonl"
        path.write_text(
            "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
            encoding="utf-8",
        )
        return snapshots

    def evidence_signatures(self: Any) -> tuple[dict[str, Any], ...]:
        return _read_jsonl(Path(self.root) / "evidence_signatures.jsonl")

    engine_module.CapitalFlowEngine.__init__ = engine_init  # type: ignore[misc]
    engine_module.CapitalFlowEngine.sync = engine_sync  # type: ignore[misc]
    repository_module.OnChainRepository.evidence_signatures = evidence_signatures  # type: ignore[attr-defined]


def apply() -> None:
    """Apply the PR #788 surface variant to canonical modules, exactly once."""

    global _APPLIED
    if _APPLIED:
        return
    _apply_discovery()
    _apply_onchain()
    _APPLIED = True
