"""Explicit Shadow operational entry point; never opens Baseline evidence stores."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pwd
import re
import sqlite3
import stat
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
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
    _NATIVE_MARKETS,
    ContractObservation,
    assemble_bound_market_sources,
    authorize_market_bindings,
    collect_contract_observation,
    collect_native_observations,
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


def _operator_profile_path() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".hunter-trust/membership-v1/shadow-runtime.json"


def _operator_file(value: object, *, private: bool = False) -> Path:
    if not isinstance(value, str):
        raise ValueError("Shadow input must be an operator-provisioned absolute path")
    path = Path(value)
    if not path.is_absolute() or str(path) != value or path.resolve(strict=True) != path:
        raise ValueError("Shadow input must be canonical and cannot use links")
    info = path.stat()
    forbidden = 0o077 if private else 0o022
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & forbidden:
        raise ValueError("Shadow input is not a protected regular operator file")
    return path


def _read_operator_json(path: Path) -> dict[str, Any]:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o077:
            raise ValueError("Shadow JSON must be a private regular operator file")
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError("Shadow operator JSON exceeds its size limit")
    document = json.loads(data)
    if not isinstance(document, dict):
        raise ValueError("Shadow operator JSON must be an object")
    return document


@dataclass(frozen=True)
class _OperatorInputs:
    trust: PinnedMembershipTrust
    pin: MembershipAnchorPin
    membership_db: Path
    registry_db: Path
    discovery_config: Path
    native_proof_directory: Path | None = None


def _load_operator_inputs() -> _OperatorInputs:
    profile = _operator_profile_path()
    for parent in (profile.parent, profile.parent.parent):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Shadow operator configuration directory must be private")
    doc = _read_operator_json(_operator_file(str(profile), private=True))
    if (
        set(doc) - {"native_proof_directory"}
        != {
            "schema_version",
            "shadow_trust",
            "membership_db",
            "registry_db",
            "discovery_config",
            "ruleset_id",
            "ruleset_updated_at",
        }
        or doc["schema_version"] != "hunter-shadow-runtime-v1"
    ):
        raise ValueError("invalid Shadow operator profile")
    trust = load_pinned_membership_trust(_read_operator_json(_operator_file(doc["shadow_trust"], private=True)))
    return _OperatorInputs(
        trust=trust,
        pin=MembershipAnchorPin(ruleset_id=doc["ruleset_id"], updated_at=doc["ruleset_updated_at"]),
        membership_db=_operator_file(doc["membership_db"]),
        registry_db=_operator_file(doc["registry_db"]),
        discovery_config=_operator_file(doc["discovery_config"]),
        native_proof_directory=(
            _operator_proof_directory(doc["native_proof_directory"]) if "native_proof_directory" in doc else None
        ),
    )


def _operator_proof_directory(value: object) -> Path:
    if not isinstance(value, str):
        raise ValueError("native proof directory must be pre-provisioned")
    directory = Path(value)
    if not directory.is_absolute() or str(directory.resolve(strict=True)) != value:
        raise ValueError("native proof directory must be canonical and cannot use links")
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o077:
        raise ValueError("native proof directory is not private and operator-owned")
    return directory


def _read_native_proof(directory: Path, digest: str) -> bytes | None:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        return None
    try:
        # Resolve the selected private directory only once for this read, then open
        # only a digest filename without following either a directory or file link.
        folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(f"{digest}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o077:
                    return None
                return stream.read(65537)
        finally:
            os.close(folder)
    except OSError:
        return None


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
    load_native_proof: Callable[[str], bytes | None] | None = None,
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
            load_native_proof=load_native_proof,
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
        fetch_native=lambda batch: collect_native_observations(provider, batch),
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
    # Report what the real Timing engine needs, without invoking its Baseline
    # readers, historical-confidence fallbacks or assessment repository.
    from hunter.timing.engine import shadow_timing_readiness

    timing_missing = shadow_timing_readiness(result.project_results, cutoff=universe.cutoff)
    observed_bindings = {row.binding for row in snapshot}
    receipt = {
        "mode": "shadow",
        "run_id": run_id,
        "cutoff": universe.cutoff.isoformat(),
        "anchor_sha256": anchor_digest,
        "membership_manifest": universe.manifest_digest,
        "admitted": len(universe.targets),
        "eligible_contract_bindings": sum(b.platform != _NATIVE_MARKETS for b in bindings),
        "eligible_native_bindings": sum(b.platform == _NATIVE_MARKETS for b in bindings),
        "remaining_contracts": sum(b.platform != _NATIVE_MARKETS and b not in observed_bindings for b in bindings),
        "remaining_native": sum(b.platform == _NATIVE_MARKETS and b not in observed_bindings for b in bindings),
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
        "timing_readiness": {
            "missing_by_target": timing_missing,
            "missing_engine_counts": dict(Counter(key for missing in timing_missing.values() for key in missing)),
            "assessment_published": False,
        },
        "deterministic_replay": True,
    }
    return receipt, ranking, snapshot


def run_contract_shadow_command(args: Any, baseline: MarketValidationConfig) -> int:
    try:
        inputs = _load_operator_inputs()
        trust = inputs.trust
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", trust.repository):
            raise ValueError("invalid GitHub repository")
        # Lexical and physical separation. Never follow a reports symlink.
        if any(path.is_symlink() for path in (_ROOT.parent, _ROOT)):
            raise ValueError("Shadow output directory cannot be a symlink")
        baseline_output = Path(baseline.output_directory).resolve()
        shadow_output = _ROOT.resolve()
        if shadow_output.is_relative_to(baseline_output) or baseline_output.is_relative_to(shadow_output):
            raise ValueError("Shadow output overlaps Baseline")
        directory = _ROOT / f"contract-{uuid4().hex}"
        discovery = load_discovery_config(inputs.discovery_config)
        inventory = _operator_file(discovery.capacity_inventory_path)
        active_path = _operator_file(discovery.registry_path)
        if any(active_path.samefile(path) for path in (inputs.registry_db, inputs.membership_db)):
            raise ValueError("the quota ledger cannot be the protected membership or canonical identity snapshot")
        # Only capacity rows in the scheduler's existing Registry are used by Shadow.
        shared_ledger = CapacityLedger(
            CandidateRegistryRepository.open_existing_capacity_ledger(active_path),
            load_capacity_inventory(inventory),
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
            _snapshot(inputs.membership_db, membership_file)
            _snapshot(inputs.registry_db, registry_file)
            receipt, ranking, observations = run_contract_shadow(
                baseline=baseline,
                history=ImmutableMembershipHistory(membership_file, repository=trust.repository),
                registry=CandidateRegistryRepository(registry_file),
                trust=trust,
                reader=_LiveAnchorReader(trust.repository, inputs.pin),
                provider=CoinGeckoProvider(
                    CoinGeckoProviderConfig(
                        request_timeout_seconds=6,
                        max_attempts=1,
                        strict_shadow_transport=True,
                    )
                ),
                run_id=directory.name,
                output_directory=directory.as_posix(),
                request_limit=args.request_limit,
                checkpoint=checkpoint,
                capacity_ledger=shared_ledger,
                wait_budget_seconds=args.wait_budget_seconds,
                previous_directory=previous_directory,
                load_native_proof=(
                    (lambda digest: _read_native_proof(inputs.native_proof_directory, digest))
                    if inputs.native_proof_directory is not None
                    else None
                ),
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
