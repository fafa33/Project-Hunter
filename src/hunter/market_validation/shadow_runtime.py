"""Explicit Shadow operational entry point; never opens Baseline evidence stores."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from hunter.acquisition.providers.coingecko import CoinGeckoProvider, CoinGeckoProviderConfig
from hunter.discovery.capacity import COINGECKO_KEYLESS_CALLS_PER_MINUTE, CapacityLedger, load_capacity_inventory
from hunter.discovery.configuration import load_discovery_config
from hunter.discovery.repository import CandidateRegistryRepository
from hunter.market_validation.configuration import MarketValidationConfig
from hunter.market_validation.membership_history import ImmutableMembershipHistory
from hunter.market_validation.renderer import MarketValidationRenderer
from hunter.market_validation.runner import EvidenceBackedProjectExecutor, MarketValidationRunner
from hunter.market_validation.shadow_market_binding import (
    ContractObservation,
    assemble_bound_market_sources,
    authorize_market_bindings,
    collect_contract_observation,
)
from hunter.market_validation.shadow_pacing import (
    Checkpoint,
    collect_paced,
    decode_observations,
)
from hunter.market_validation.trusted_membership import (
    ExternalAnchorReader,
    GitHubAnchorReader,
    MembershipAnchorPin,
    PinnedMembershipTrust,
    load_pinned_membership_trust,
)

_ROOT = Path("reports/market_validation_shadow")


@dataclass(frozen=True)
class _ProtectedGitHubStore:
    repository: str

    def request(self, path: str) -> Any:
        return json.loads(subprocess.check_output(("gh", "api", f"repos/{self.repository}/{path}"), timeout=15))

    def read_files(self, ref: str, names: frozenset[str]) -> tuple[str, tuple]:
        # Resolve once, then read immutable content by commit rather than branch.
        if not ref.startswith("refs/heads/"):
            raise ValueError("unexpected Anchor ref")
        sha = self.request(f"git/ref/{ref.removeprefix('refs/')}")["object"]["sha"]
        if not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise ValueError("invalid Anchor commit")
        files = {
            name: base64.b64decode(self.request(f"contents/{name}?ref={sha}")["content"]) for name in sorted(names)
        }
        return sha, ((sha, files),)


class _LiveAnchorReader(ExternalAnchorReader):
    def __init__(self, repository: str, pin: MembershipAnchorPin) -> None:
        self.store = _ProtectedGitHubStore(repository)
        self.pin = pin

    def read_signed_head(self, repository: str) -> str:
        from urllib.parse import quote

        branch = self.pin.ref.removeprefix("refs/heads/")
        reader = GitHubAnchorReader(
            self.store.repository,
            store=self.store,
            pin=self.pin,
            ruleset=self.store.request(f"rulesets/{self.pin.ruleset_id}"),
            branch_rules=self.store.request(f"rules/branches/{quote(branch, safe='')}"),
        )
        return reader.read_signed_head(repository)


def _snapshot(source: Path, target: Path) -> None:
    with sqlite3.connect(source.resolve(strict=True).as_uri() + "?mode=ro", uri=True) as original:
        with sqlite3.connect(target) as copy:
            original.backup(copy)


def _previous_snapshot(directory: Path, anchor_digest: str) -> tuple[ContractObservation, ...]:
    # Only import an output written by the previous local Shadow path.
    receipt = directory / "receipt.json"
    snapshot = directory / "observations.json"
    if (
        any(p.is_symlink() for p in (directory, receipt, snapshot))
        or directory.stat().st_mode & 0o077
        or directory.stat().st_uid != os.getuid()
    ):
        raise ValueError("untrusted previous Shadow output")
    doc = json.loads(receipt.read_text(encoding="utf-8"))
    if doc["mode"] != "shadow" or doc["run_id"] != directory.name or doc["anchor_sha256"] != anchor_digest:
        raise ValueError("previous Shadow snapshot belongs to another authorization")
    payload = snapshot.read_bytes()
    if hashlib.sha256(payload).hexdigest() != doc["snapshot_sha256"]:
        raise ValueError("previous Shadow snapshot digest mismatch")
    return decode_observations(json.loads(payload))


def run_contract_shadow(
    *,
    baseline: MarketValidationConfig,
    history: ImmutableMembershipHistory,
    registry: CandidateRegistryRepository,
    trust: PinnedMembershipTrust,
    reader: ExternalAnchorReader,
    provider: CoinGeckoProvider,
    run_id: str,
    output_directory: str,
    request_limit: int,
    checkpoint: Checkpoint,
    capacity_ledger: CapacityLedger,
    wait_budget_seconds: int,
    previous_directory: Path | None = None,
) -> tuple[dict[str, Any], str, tuple[ContractObservation, ...]]:
    if not 1 <= request_limit <= 50:
        raise ValueError("Shadow request limit must be between 1 and 50")
    anchor = reader.read_signed_head(trust.repository)
    anchor_digest = hashlib.sha256(anchor.encode()).hexdigest()

    def prepare(cutoff: datetime):
        return authorize_market_bindings(
            history,
            registry,
            trust=trust,
            signed_external_anchor=anchor,
            cutoff=cutoff,
            run_id=run_id,
            baseline_run_id=baseline.run_id,
            policy_version="adr-0040-v1",
            output_directory=output_directory,
            baseline_output_directory=baseline.output_directory,
        )

    planned, bindings = prepare(datetime.now(UTC))
    if not planned.runnable:
        raise ValueError("fewer than 50 distinct signed identities")
    collection = collect_paced(
        checkpoint,
        bindings,
        ledger=capacity_ledger,
        anchor_digest=anchor_digest,
        fetch=lambda binding: collect_contract_observation(provider, binding),
        request_limit=request_limit,
        wait_budget_seconds=wait_budget_seconds,
        seed=_previous_snapshot(previous_directory, anchor_digest) if previous_directory else (),
    )

    universe, final_bindings = prepare(datetime.now(UTC))
    if not universe.runnable or final_bindings != bindings or universe.targets != planned.targets:
        raise ValueError("signed inputs changed during collection")
    snapshot = collection.observations
    sources, rejections = assemble_bound_market_sources(universe, final_bindings, snapshot)
    replayed, replay_rejections = assemble_bound_market_sources(universe, final_bindings, tuple(reversed(snapshot)))
    if sources != replayed or rejections != replay_rejections:
        raise ValueError("inconsistent evidence replay")
    config = MarketValidationConfig(
        run_id=universe.run_id,
        effective_at=universe.cutoff,
        output_directory=output_directory,
        project_universe=universe.targets,
    )
    runner = MarketValidationRunner(config, executor=EvidenceBackedProjectExecutor(universe.cutoff, sources))
    result = runner.run()
    renderer = MarketValidationRenderer()
    ranking = renderer.render_json(result)
    if ranking != renderer.render_json(runner.run()) or reader.read_signed_head(trust.repository) != anchor:
        raise ValueError("Shadow replay or external Anchor changed")
    receipt = {
        "mode": "shadow",
        "run_id": run_id,
        "cutoff": universe.cutoff.isoformat(),
        "anchor_sha256": anchor_digest,
        "membership_manifest": universe.manifest_digest,
        "admitted": len(universe.targets),
        "eligible_contract_bindings": len(bindings),
        "remaining_contracts": collection.remaining,
        "provider_call_count": collection.provider_call_count,
        "reused_observations": collection.reused_count,
        "next_request_not_before": collection.next_allowed_at,
        "observations": len(snapshot),
        "connected": sorted(sources),
        "provider_errors": collection.errors,
        "keyless_target_calls_per_minute": COINGECKO_KEYLESS_CALLS_PER_MINUTE,
        "rate_limit_events": collection.rate_limit_events,
        "rejected": rejections,
        "decisions": dict(Counter(row.committee_decision for row in result.project_results)),
        "missing_engine_counts": dict(Counter(k for row in result.project_results for k in row.missing_evidence)),
        "champion": result.champion_project_id,
        "deterministic_replay": True,
    }
    return receipt, ranking, snapshot


def run_contract_shadow_command(args: Any, baseline: MarketValidationConfig) -> int:
    try:
        doc = json.loads(Path(args.shadow_trust).read_text(encoding="utf-8"))
        trust: PinnedMembershipTrust = load_pinned_membership_trust(doc)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", trust.repository):
            raise ValueError("invalid GitHub repository")
        pin = MembershipAnchorPin(ruleset_id=args.ruleset_id, updated_at=args.ruleset_updated_at)
        # Lexical and physical separation. Never follow a reports symlink.
        if any(path.is_symlink() for path in (_ROOT.parent, _ROOT)):
            raise ValueError("Shadow output directory cannot be a symlink")
        baseline_output = Path(baseline.output_directory).resolve()
        shadow_output = _ROOT.resolve()
        if shadow_output.is_relative_to(baseline_output) or baseline_output.is_relative_to(shadow_output):
            raise ValueError("Shadow output overlaps Baseline")
        directory = _ROOT / f"contract-{uuid4().hex}"
        discovery_path = Path(args.discovery_config).resolve(strict=True)
        discovery = load_discovery_config(discovery_path)
        inventory = Path(discovery.capacity_inventory_path)
        ledger_db = Path(discovery.registry_path)
        if not inventory.is_absolute() or not ledger_db.is_absolute():
            raise ValueError("use the scheduler's discovery config with absolute inventory and Registry paths")
        active_path = ledger_db.resolve(strict=True)
        if active_path in (Path(args.registry_db).resolve(strict=True), Path(args.membership_db).resolve(strict=True)):
            raise ValueError("the quota ledger cannot be the protected membership or canonical identity snapshot")
        # Only capacity rows in the scheduler's existing Registry are used by Shadow.
        shared_ledger = CapacityLedger(
            CandidateRegistryRepository.open_existing_capacity_ledger(active_path),
            load_capacity_inventory(inventory.resolve(strict=True)),
            max_wait_seconds=300,
            max_wait_cycles=300,
        )
        shared_ledger.require_shared_coingecko_quota()
        if args.resume_run and not re.fullmatch(r"contract-[a-f0-9]{32}", args.resume_run):
            raise ValueError("invalid previous Shadow run ID")
        previous_directory = _ROOT / args.resume_run if args.resume_run else None
        with (
            Checkpoint.locked(_ROOT) as checkpoint,
            tempfile.TemporaryDirectory(prefix="hunter-shadow-db-") as work,
        ):
            temp = Path(work)
            membership_file = temp / "membership.sqlite"
            registry_file = temp / "registry.sqlite"
            _snapshot(Path(args.membership_db), membership_file)
            _snapshot(Path(args.registry_db), registry_file)
            receipt, ranking, observations = run_contract_shadow(
                baseline=baseline,
                history=ImmutableMembershipHistory(membership_file, repository=trust.repository),
                registry=CandidateRegistryRepository(registry_file),
                trust=trust,
                reader=_LiveAnchorReader(trust.repository, pin),
                provider=CoinGeckoProvider(
                    CoinGeckoProviderConfig(
                        request_timeout_seconds=6,
                        max_attempts=1,
                    )
                ),
                run_id=directory.name,
                output_directory=directory.as_posix(),
                request_limit=args.request_limit,
                checkpoint=checkpoint,
                capacity_ledger=shared_ledger,
                wait_budget_seconds=args.wait_budget_seconds,
                previous_directory=previous_directory,
            )
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        snapshot = json.dumps([asdict(item) for item in observations], default=str, sort_keys=True)
        (directory / "observations.json").write_text(snapshot, encoding="utf-8")
        (directory / "ranking.json").write_text(ranking, encoding="utf-8")
        receipt["snapshot_sha256"] = hashlib.sha256(snapshot.encode()).hexdigest()
        receipt["ranking_sha256"] = hashlib.sha256(ranking.encode()).hexdigest()
        (directory / "receipt.json").write_text(json.dumps(receipt, sort_keys=True, indent=2), encoding="utf-8")
        print(json.dumps({"directory": str(directory), **receipt}, sort_keys=True))
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, sqlite3.Error) as exc:
        print(f"Shadow stopped: {exc}")
        return 2
    return 0
