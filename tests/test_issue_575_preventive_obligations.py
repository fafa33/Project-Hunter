"""Executable preventive obligations for Issue #575's three known PR #788 cases.

The discovery and onchain fixtures are self-contained and version-adaptive:
they execute the real product APIs on this candidate and on an isolated PR
#788 overlay without skipping. Optional product-only surfaces are exercised
when present, never treated as a reason to skip a mandatory selector.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import hunter_connector_write_ingress as ingress
import hunter_pre_ready_review as review
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
import hunter_ci_impact as ci_impact  # noqa: E402
import hunter_validation_receipt as receipts  # noqa: E402
import hunter_workflow_state as ws  # noqa: E402

PR788_FIXTURE_SOURCE = "332638330f8b0a97dc40245e7e315239cd655168"
PR788_FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "issue_575" / "pr788_product"
PR788_VARIANT_PATH = ROOT / "tests" / "fixtures" / "issue_575" / "pr788_overlay_variant.py"
PR788_VARIANT_NAME = "pr788-surface-v1"
ONCHAIN_NOW = datetime(2026, 7, 13, tzinfo=UTC)
SURFACE_ADDRESS = "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2"
OTHER_SURFACE = "0x0000000000000000000000000000000000000a01"
PROJECT_TOKEN = "0x0000000000000000000000000000000000000c03"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def _overlay_manifest(root: Path) -> dict[str, Any]:
    """Validate a descriptor-only overlay without importing anything from it."""

    manifest = json.loads((root / "MANIFEST.json").read_text(encoding="utf-8"))
    if manifest.get("schema") != "hunter-issue-575-product-variant-v1":
        raise AssertionError("unsupported PR #788 overlay schema")
    if manifest.get("source_commit") != PR788_FIXTURE_SOURCE:
        raise AssertionError("PR #788 fixture source identity mismatch")
    if manifest.get("variant") != PR788_VARIANT_NAME:
        raise AssertionError("PR #788 fixture content mismatch: variant")
    digest = hashlib.sha256(PR788_VARIANT_PATH.read_bytes()).hexdigest()
    if manifest.get("variant_sha256") != digest:
        raise AssertionError("PR #788 fixture content mismatch: variant digest")
    return manifest


def _ensure_product_import_paths() -> None:
    overlay = os.environ.get("HUNTER_575_PRODUCT_OVERLAY")
    if overlay:
        _overlay_manifest(Path(overlay))
        # The overlay selects a repository-owned executable variant. It never
        # supplies executable code or redirects product imports outside the
        # candidate checkout: the variant patches canonical modules in place.
        name = "hunter575_pr788_overlay_variant"
        module = sys.modules.get(name)
        if module is None:
            spec = importlib.util.spec_from_file_location(name, PR788_VARIANT_PATH)
            if spec is None or spec.loader is None:
                raise AssertionError("PR #788 variant cannot be loaded")
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            module.apply()
    for path in (ROOT / "src", ROOT / "tests"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))


def _has_field(model: Any, name: str) -> bool:
    return name in {field.name for field in fields(model)}


# --- Discovery fixtures (independent of onchain fixtures) --------------------------------------------------


def _gecko_pool_payload(network: str, pool_address: str, token_address: str) -> dict[str, object]:
    quote = "So111" if network == "solana" else "0xweth"
    return {
        "data": [
            {
                "attributes": {"address": pool_address, "name": "Pool", "reserve_in_usd": "100"},
                "relationships": {
                    "base_token": {"data": {"id": f"{network}_{token_address}"}},
                    "quote_token": {"data": {"id": f"{network}_{quote}"}},
                    "dex": {"data": {"id": "dex"}},
                },
            }
        ],
        "included": [
            {
                "id": f"{network}_{token_address}",
                "type": "token",
                "attributes": {"name": "Base Token", "symbol": "BASE", "address": token_address},
            },
            {
                "id": f"{network}_{quote}",
                "type": "token",
                "attributes": {"name": "Quote Token", "symbol": "QUOTE", "address": quote},
            },
        ],
    }


class _FakeGeckoApi:
    def __init__(
        self,
        catalogues: dict[int, list[dict[str, object]]],
        pools: dict[tuple[str, int], object],
        *,
        trending: tuple[dict[str, object], ...] | None = None,
    ) -> None:
        self.catalogues = catalogues
        self.pools = pools
        self.trending = trending
        self.trending_index = 0
        self.calls: list[tuple[str, int]] = []

    def __call__(self, provider: object, path: str, params: dict[str, object], meter: object = None) -> object:
        if meter is not None:
            meter.consume(time.sleep)  # type: ignore[attr-defined]
        page = int(str(params.get("page", 1)))
        self.calls.append((path, page))
        if path == "/networks":
            return {
                "data": self.catalogues.get(page, []),
                "links": {"next": page + 1} if page < max(self.catalogues, default=0) else None,
            }
        if path == "/networks/trending_pools":
            if self.trending is not None:
                index = min(self.trending_index, len(self.trending) - 1)
                self.trending_index += 1
                return self.trending[index]
            return self.pools.get(("trending", page), _gecko_pool_payload("eth", "0xtrending", "0xtoken1"))
        if path.startswith("/networks/") and path.endswith("/pools"):
            network = path.split("/")[2]
            return self.pools.get((network, page), {"data": [], "included": []})
        raise AssertionError(f"unexpected path: {path}")


def _discovery_api() -> SimpleNamespace:
    _ensure_product_import_paths()
    configuration = importlib.import_module("hunter.discovery.configuration")
    engine = importlib.import_module("hunter.discovery.engine")
    providers = importlib.import_module("hunter.discovery.providers")
    repository = importlib.import_module("hunter.discovery.repository")
    return SimpleNamespace(
        DiscoveryConfig=configuration.DiscoveryConfig,
        DiscoveryProviderConfig=configuration.DiscoveryProviderConfig,
        CandidateDiscoveryEngine=engine.CandidateDiscoveryEngine,
        GeckoTerminalDiscoveryProvider=providers.GeckoTerminalDiscoveryProvider,
        CoinGeckoDiscoveryProvider=providers.CoinGeckoDiscoveryProvider,
        CandidateRegistryRepository=repository.CandidateRegistryRepository,
        overlay=_has_field(configuration.DiscoveryConfig, "capacity_inventory_path"),
    )


def _discovery_case_b_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, _FakeGeckoApi, bool]:
    api = _discovery_api()
    if api.overlay:
        fake = _FakeGeckoApi(
            {1: [{"id": "eth"}], 2: [{"id": "solana"}]},
            {
                ("eth", 1): _gecko_pool_payload("eth", "0xpool1", "0xtoken1"),
                ("solana", 1): _gecko_pool_payload("solana", "pool1", "TokenA"),
            },
        )
    else:
        trending = tuple(_gecko_pool_payload("eth", f"0xpool{index}", f"0x{index + 1:040x}") for index in range(4))
        fake = _FakeGeckoApi({}, {}, trending=trending)

    def get(provider: object, path: str, params: dict[str, object], meter: object = None) -> object:
        return fake(provider, path, params, meter)

    monkeypatch.setattr(api.GeckoTerminalDiscoveryProvider, "_get", get)

    provider_kwargs: dict[str, Any] = {"enabled": True, "limit": 4}
    if _has_field(api.DiscoveryProviderConfig, "max_requests_per_cycle"):
        # Two catalogue pages plus one pool request per network is four calls.
        provider_kwargs.update(max_requests_per_cycle=4, min_interval_seconds=0.0)
    config = api.DiscoveryConfig(providers={"geckoterminal": api.DiscoveryProviderConfig(**provider_kwargs)})
    repository = api.CandidateRegistryRepository(tmp_path / "candidates.sqlite")

    def make_engine() -> Any:
        return api.CandidateDiscoveryEngine(
            repository,
            config,
            providers={"geckoterminal": api.GeckoTerminalDiscoveryProvider()},
        )

    return repository, make_engine, fake, bool(api.overlay)


def test_case_b_pagination_budget_does_not_discard_acquired_catalogue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every fetched network catalogue observation must survive page/budget transitions."""
    repository, make_engine, fake, overlay = _discovery_case_b_fixture(tmp_path, monkeypatch)
    for _ in range(4):
        run = make_engine().sync_provider("geckoterminal")
        assert run.status in {"succeeded", "partial"}, run.message

    assert fake.calls, "discovery provider never executed an authenticated fixture request"
    if overlay and hasattr(repository, "network_observations"):
        assert repository.network_observations(), "acquired network catalogue observations were discarded"
    assert len(repository.list_candidates(limit=100)) >= 4, "acquired candidates were discarded between cycles"


def test_case_c_explicit_limit_still_obeys_request_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit candidate limit must not bypass a configured request allowance."""
    api = _discovery_api()
    pages: list[int] = []

    def fetch(_self: Any, _path: str, params: dict[str, Any], meter: Any = None) -> list[dict[str, str]]:
        if meter is not None:
            meter.consume(time.sleep)
        page = int(params["page"])
        pages.append(page)
        return [{"id": f"asset-{page}-{index}", "name": f"Asset {page}-{index}"} for index in range(250)]

    monkeypatch.setattr(api.CoinGeckoDiscoveryProvider, "_get", fetch)
    provider_kwargs: dict[str, Any] = {"enabled": True, "limit": 250}
    if _has_field(api.DiscoveryProviderConfig, "max_requests_per_cycle"):
        provider_kwargs.update(max_requests_per_cycle=1, min_interval_seconds=0.0)
    config = api.DiscoveryConfig(providers={"coingecko": api.DiscoveryProviderConfig(**provider_kwargs)})
    repository = api.CandidateRegistryRepository(tmp_path / "candidates.sqlite")
    engine = api.CandidateDiscoveryEngine(
        repository,
        config,
        providers={"coingecko": api.CoinGeckoDiscoveryProvider(per_page=250)},
    )
    engine.sync_provider("coingecko", limit=750)

    if api.overlay:
        assert len(pages) <= 1, f"request allowance=1 but pages fetched={pages}"
    else:
        # This candidate has no request-budget field: the explicit limit is the
        # only allowance, so the real provider must fetch exactly three pages.
        assert pages == [1, 2, 3], pages


# --- Onchain fixtures (independent of discovery fixtures) --------------------------------------------------


class _StaticTransport:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def rpc(self, method: str, params: tuple[object, ...]) -> object:
        self.calls.append(method)
        if method == "eth_chainId":
            return hex(1)
        if method == "eth_blockNumber":
            return hex(1_000)
        if method == "eth_getBlockByNumber":
            number = 936 if params and params[0] == "finalized" else int(str(params[0]), 16)
            return {"number": hex(number), "hash": "0x" + "ef" * 32, "timestamp": hex(int(ONCHAIN_NOW.timestamp()))}
        if method == "eth_getBalance":
            return hex(10**18)
        if method == "eth_getLogs":
            return [{"transactionHash": "0xtx", "logIndex": hex(7)}]
        raise AssertionError(method)


class _TwoSurfaceTransport(_StaticTransport):
    def rpc(self, method: str, params: tuple[object, ...]) -> object:
        if method == "eth_getTransactionReceipt":
            logs = cast(list[dict[str, Any]], self.rpc("eth_getLogs", ()))
            return {**logs[0], "status": "0x1", "logs": logs}
        if method == "eth_getLogs":
            return [
                {
                    "address": PROJECT_TOKEN,
                    "topics": [
                        TRANSFER_TOPIC,
                        "0x" + OTHER_SURFACE[2:].zfill(64),
                        "0x" + SURFACE_ADDRESS[2:].zfill(64),
                    ],
                    "data": "0x" + format(2_500_000, "064x"),
                    "transactionHash": "0x" + "ab" * 32,
                    "logIndex": "0x7",
                    "blockNumber": "0x384",
                    "blockHash": "0x" + "ef" * 32,
                }
            ]
        return super().rpc(method, params)


def _onchain_api() -> SimpleNamespace:
    _ensure_product_import_paths()
    configuration = importlib.import_module("hunter.onchain.configuration")
    engine = importlib.import_module("hunter.onchain.engine")
    models = importlib.import_module("hunter.onchain.models")
    adapters = importlib.import_module("hunter.onchain.adapters")
    registry = importlib.import_module("hunter.onchain.registry")
    repository = importlib.import_module("hunter.onchain.repository")
    return SimpleNamespace(
        OnChainConfig=configuration.OnChainConfig,
        CapitalFlowEngine=engine.CapitalFlowEngine,
        EVMJsonRpcAdapter=adapters.EVMJsonRpcAdapter,
        OnChainSurface=models.OnChainSurface,
        ChainConfig=models.ChainConfig,
        AssetConfig=models.AssetConfig,
        SurfaceRegistry=registry.SurfaceRegistry,
        OnChainRepository=repository.OnChainRepository,
        overlay=_has_field(configuration.OnChainConfig, "dex_pools"),
    )


def _onchain_case_a_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[SimpleNamespace, dict[str, Any]]:
    api = _onchain_api()
    key: Any = None
    engine_kwargs: dict[str, Any] = {}
    if api.overlay:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from hunter.execution import FixedClock
        from hunter.onchain.evidence import (  # type: ignore[import-not-found,import-untyped]
            TRUST_FILE_ENV,
            write_signing_key,
            write_trust_document,
        )

        key = Ed25519PrivateKey.generate()
        key_path = tmp_path / "signing.key"
        trust_path = tmp_path / "trust.json"
        write_signing_key(key_path, key)
        write_trust_document(trust_path, key)
        monkeypatch.setenv(TRUST_FILE_ENV, str(trust_path))
        engine_kwargs = {"evidence_signing_key": key, "clock": FixedClock(ONCHAIN_NOW)}

    def surface(address: str, evidence_id: str) -> Any:
        return api.OnChainSurface(
            project="aave",
            chain_id=1,
            network="ethereum",
            address=address,
            address_type="lending_market",
            protocol_role="aave_v3_pool",
            asset_scope="protocol_collateral",
            source_url="https://etherscan.io/address/" + address,
            source_type="verified_block_explorer",
            verification_timestamp=ONCHAIN_NOW,
            confidence=0.95,
            active=True,
            valid_from=ONCHAIN_NOW,
            evidence_id=evidence_id,
        )

    chain = api.ChainConfig(
        chain_id=1,
        network="ethereum",
        family="evm",
        enabled=True,
        rpc_endpoint="https://a.example",
        rpc_endpoints=("https://a.example", "https://b.example", "https://c.example"),
        rpc_env=None,
        explorer_url="https://etherscan.io",
        finality_depth=64,
        max_block_range=5000,
        polling_interval_seconds=300,
        retry_limit=1,
        timeout_seconds=1,
    )
    config = api.OnChainConfig(
        enabled=True,
        version="test",
        chains=(chain,),
        tracked_assets=(api.AssetConfig(1, "TEST", "stablecoin", 6, PROJECT_TOKEN),),
        surfaces=(surface(SURFACE_ADDRESS, "surface-evidence-1"), surface(OTHER_SURFACE, "surface-evidence-2")),
        snapshot_windows=("24h",),
        retention={"runtime_root": "unused"},
    )
    repository = api.OnChainRepository(tmp_path / "runtime")
    validation = api.SurfaceRegistry(config).validate()
    assert validation.valid and len(api.SurfaceRegistry(config).surfaces_for_project("aave")) >= 2, validation.issues
    engine = api.CapitalFlowEngine(
        config,
        repository=repository,
        adapters={1: api.EVMJsonRpcAdapter(chain, transport_factory=lambda _: _TwoSurfaceTransport())},
        **engine_kwargs,
    )
    return api, {"engine": engine, "repository": repository}


def test_case_a_surface_bound_signature_identity_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two surfaces, one transfer: distinct signed payloads must not share one identity."""
    api, fixture = _onchain_case_a_fixture(tmp_path, monkeypatch)
    fixture["engine"].sync()

    if api.overlay:
        signatures = fixture["repository"].evidence_signatures()
        assert signatures, "PR #788 overlay did not persist signed evidence"
        identities = {str(item.get("surface_evidence_id")) for item in signatures}
        assert len(identities) == len(signatures), "distinct signed surface observations share one signature identity"
    raw_ids = {
        str(item.get("evidence_id"))
        for item in fixture["repository"].raw()
        if item.get("event_type") == "erc20_transfer" and item.get("evidence_id")
    }
    assert len(raw_ids) == 2, f"two surfaces must keep two transfer evidence identities, got {sorted(raw_ids)}"


# --- Canonical obligation execution and version overlays ---------------------------------------------------


def _committed_candidate_repo(tmp_path: Path) -> Path:
    """Snapshot committed content plus current candidate edits into a clean repo.

    Preventive evidence binds only to a clean tree. The exact candidate bytes
    are copied from the real worktree, then committed in an isolated repo so the
    CLI exercises the same content without mutating the governed checkout.
    """
    destination = tmp_path / "candidate"
    destination.mkdir()
    archive = subprocess.run(("git", "archive", "HEAD"), cwd=ROOT, capture_output=True, check=True).stdout
    subprocess.run(("tar", "-x", "-C", str(destination)), input=archive, check=True)
    tracked_changes = subprocess.run(
        ("git", "diff", "--name-only"),
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    untracked = subprocess.run(
        ("git", "ls-files", "--others", "--exclude-standard"),
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    changed = [*tracked_changes, *untracked]
    for relative in changed:
        target = destination / relative
        source = ROOT / relative
        if not source.exists():
            if target.exists():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    subprocess.run(("git", "init", "-q"), cwd=destination, check=True)
    subprocess.run(("git", "add", "-A"), cwd=destination, check=True)
    subprocess.run(
        (
            "git",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=test",
            "commit",
            "-qm",
            "candidate",
        ),
        cwd=destination,
        check=True,
    )
    return destination


def _run_preventive_cli(root: Path, *changed_paths: str, env: dict[str, str] | None = None) -> dict[str, Any]:
    command = [sys.executable, "scripts/hunter_preventive_obligations.py", "--root", str(root)]
    for path in changed_paths:
        command.extend(("--changed-path", path))
    completed = subprocess.run(command, cwd=root, capture_output=True, text=True, check=False, env=env)
    payload = next(
        line.split(": ", 1)[1]
        for line in completed.stdout.splitlines()
        if line.startswith("[Hunter Preventive Obligations] ")
    )
    record = json.loads(payload)
    assert completed.returncode == int(record["exit_code"]), completed.stderr
    return record


def test_discovery_preventive_cli_executes_every_mandatory_selector(tmp_path: Path) -> None:
    """The registered discovery path must execute both selectors, never skip them."""
    root = _committed_candidate_repo(tmp_path)
    record = _run_preventive_cli(root, "src/hunter/discovery/providers.py")
    assert record["outcome"] == "passed"
    # PO-575-E binds the DFF-064 recurrence: a failing network pool endpoint must
    # be deferred while the rest of the GeckoTerminal scan advances.
    # PO-575-F binds the DFF-075 identity refresh: bounded rediscovery and pagination provenance.
    assert {"PO-575-B", "PO-575-C", "PO-575-E", "PO-575-F"} <= set(record["obligations"])
    # Registry-guarded families add derived obligations for the same guard files;
    # they extend execution and never replace an authored PO-575 obligation.
    assert all(
        item.startswith(ci_impact.DERIVED_OBLIGATION_PREFIX) or item in {"PO-575-B", "PO-575-C", "PO-575-E", "PO-575-F"}
        for item in record["obligations"]
    )
    # 5 authored test_inputs: 2 for PO-575-F selectors + 1 onchain (PO-575-E) + 1 each for PO-575-B,C
    assert len(record["test_inputs"]) >= 5
    assert all(item["tests"] > 0 for item in record["test_inputs"])
    assert all(item["skipped"] == 0 for item in record["test_inputs"])
    assert all(item["failures"] == 0 and item["errors"] == 0 for item in record["test_inputs"])
    assert record["evidence_digest"] == ci_impact.evidence_digest(
        {key: value for key, value in record.items() if key != "evidence_digest"}
    )


def test_onchain_preventive_cli_executes_every_mandatory_selector(tmp_path: Path) -> None:
    """The canonical onchain obligations must execute against real product APIs."""
    root = _committed_candidate_repo(tmp_path)
    record = _run_preventive_cli(
        root,
        "src/hunter/onchain/engine.py",
        "src/hunter/onchain/evidence.py",
        "src/hunter/onchain/repository.py",
        "tests/test_onchain_capital_flow_acquisition.py",
    )
    assert record["outcome"] == "passed"
    # PO-575-A (DFF-087) and PO-575-D (DFF-073/DFF-076/DFF-099 recurrences) both apply.
    assert {"PO-575-A", "PO-575-D"} <= set(record["obligations"])
    # Derived proofs for the same guard files execute in addition, never instead.
    assert all(
        item.startswith(ci_impact.DERIVED_OBLIGATION_PREFIX)
        or item in {"PO-575-A", "PO-575-D", "PO-587-ONCHAIN-EVIDENCE-PARITY"}
        for item in record["obligations"]
    )
    assert len(record["test_inputs"]) >= 7
    assert all(item["tests"] > 0 for item in record["test_inputs"])
    assert all(item["skipped"] == 0 for item in record["test_inputs"])
    assert all(item["failures"] == 0 and item["errors"] == 0 for item in record["test_inputs"])


def _materialize_pr788_fixture(destination: Path) -> None:
    """Materialize a descriptor-only overlay for the repository-owned variant.

    A clean deterministic checkout has no unrelated PR #788 Git object and no
    copied product tree. Only the validated descriptor is copied; executable
    behavior comes from the pinned canonical variant, never from the overlay.
    """
    _overlay_manifest(PR788_FIXTURE_ROOT)
    actual = {str(path.relative_to(PR788_FIXTURE_ROOT)) for path in PR788_FIXTURE_ROOT.rglob("*") if path.is_file()}
    if actual != {"MANIFEST.json", "README.md"}:
        raise AssertionError("PR #788 fixture file set differs from its manifest")
    destination.mkdir(parents=True, exist_ok=True)
    for name in sorted(actual):
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((PR788_FIXTURE_ROOT / name).read_bytes())


def test_pr788_product_overlay_executes_all_three_selectors(tmp_path: Path) -> None:
    """Compatibility with PR #788 is proved in an isolated repository-owned overlay."""
    overlay = tmp_path / "pr788-product"
    _materialize_pr788_fixture(overlay)
    assert (overlay / "MANIFEST.json").is_file()
    assert not (overlay / "src").exists(), "the overlay must not carry copied product source"
    selectors = (
        "tests/test_issue_575_preventive_obligations.py::test_case_a_surface_bound_signature_identity_collision",
        "tests/test_issue_575_preventive_obligations.py::test_case_b_pagination_budget_does_not_discard_acquired_catalogue",
        "tests/test_issue_575_preventive_obligations.py::test_case_c_explicit_limit_still_obeys_request_budget",
    )
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env["HUNTER_575_PRODUCT_OVERLAY"] = str(overlay)
    report = tmp_path / "pr788-junit.xml"
    completed = subprocess.run(
        (
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:randomly",
            f"--junitxml={report}",
            *selectors,
        ),
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    counts = ci_impact._junit_counts(report)
    accepted, problem = ci_impact.junit_success(counts, selectors=selectors, returncode=completed.returncode)
    assert accepted, f"{problem}\n{completed.stdout + completed.stderr}"


@pytest.mark.parametrize(
    ("overrides", "returncode", "expected"),
    [
        ({}, 0, ""),
        ({}, 1, "pytest returncode 1"),
        ({"tests": 0}, 0, "no executed tests"),
        ({"failures": 1}, 0, "failures=1"),
        ({"errors": 1}, 0, "errors=1"),
        ({"skipped": 1}, 0, "skipped=1"),
        ({"cases": []}, 0, "JUnit case count"),
        (
            {
                "cases": [
                    "tests.test_issue_575_preventive_obligations::test_case_a_surface_bound_signature_identity_collision",
                    "tests.test_issue_575_preventive_obligations::test_case_b_pagination_budget_does_not_discard_acquired_catalogue",
                    "tests.test_issue_575_preventive_obligations::test_case_c_explicit_limit_was_substituted",
                ]
            },
            0,
            "required selectors did not execute",
        ),
        ({"skipped": "1"}, 0, "malformed JUnit outcome counts"),
    ],
)
def test_junit_acceptance_rejects_failed_or_substituted_evidence(
    overrides: dict[str, Any], returncode: int, expected: str
) -> None:
    """Only a clean, complete, exact-selector JUnit record may be accepted."""
    cases = [
        "tests.test_issue_575_preventive_obligations::test_case_a_surface_bound_signature_identity_collision",
        "tests.test_issue_575_preventive_obligations::test_case_b_pagination_budget_does_not_discard_acquired_catalogue",
        "tests.test_issue_575_preventive_obligations::test_case_c_explicit_limit_still_obeys_request_budget",
    ]
    counts: dict[str, Any] = {"tests": 3, "failures": 0, "errors": 0, "skipped": 0, "cases": cases}
    counts.update(overrides)
    accepted, problem = ci_impact.junit_success(
        counts,
        selectors=(
            "tests/test_issue_575_preventive_obligations.py::test_case_a_surface_bound_signature_identity_collision",
            "tests/test_issue_575_preventive_obligations.py::test_case_b_pagination_budget_does_not_discard_acquired_catalogue",
            "tests/test_issue_575_preventive_obligations.py::test_case_c_explicit_limit_still_obeys_request_budget",
        ),
        returncode=returncode,
    )
    assert accepted is (expected == "")
    if expected:
        assert expected in problem


def test_inherited_product_overlay_is_ignored_by_preventive_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller's foreign overlay cannot redirect preventive evidence away from the candidate."""
    overlay = tmp_path / "valid-product"
    _materialize_pr788_fixture(overlay)
    foreign = tmp_path / "foreign-product"
    _materialize_pr788_fixture(foreign)
    descriptor = json.loads((foreign / "MANIFEST.json").read_text(encoding="utf-8"))
    descriptor["variant"] = "foreign-variant"
    (foreign / "MANIFEST.json").write_text(json.dumps(descriptor, sort_keys=True) + "\n", encoding="utf-8")
    monkeypatch.setenv("HUNTER_575_PRODUCT_OVERLAY", str(foreign))
    with pytest.raises(AssertionError, match="content mismatch"):
        _ensure_product_import_paths()
    monkeypatch.setenv("HUNTER_575_PRODUCT_OVERLAY", str(overlay))
    candidate = _committed_candidate_repo(tmp_path)
    obligations = (
        {
            "id": "PO-575-B",
            "changed_paths": (),
            "selectors": [
                "tests/test_issue_575_preventive_obligations.py::test_case_b_pagination_budget_does_not_discard_acquired_catalogue"
            ],
        },
    )
    record, code = ci_impact.execute_obligations(candidate, obligations, cwd=candidate)
    assert code == 0, record
    assert record["outcome"] == "passed", record
    assert record["test_inputs"][0]["tests"] > 0, record
    assert record["test_inputs"][0]["skipped"] == 0, record
    assert record["content_identity"] == receipts.commit_tree_identity(candidate, "HEAD")


def test_preventive_obligations_cover_known_cases() -> None:
    """The canonical obligation data must stay bound to the known findings."""
    obligations, error = ci_impact.load_obligations(ROOT)
    assert not error, error
    identifiers = {str(item["id"]) for item in obligations}
    assert {"PO-575-A", "PO-575-B", "PO-575-C", "PO-575-D", "PO-575-E", "PO-575-F"} <= identifiers
    case_c = next(item for item in obligations if item["id"] == "PO-575-C")
    assert "PRRT_kwDOTRDHr868k0Fu" in case_c["finding_ids"]
    assert "4713782958" in case_c["finding_ids"]


def test_applicable_obligations_select_all_three_cases() -> None:
    obligations, error = ci_impact.load_obligations(ROOT)
    assert not error, error
    changed = (
        "src/hunter/onchain/engine.py",
        "src/hunter/onchain/evidence.py",
        "src/hunter/discovery/engine.py",
        "src/hunter/discovery/providers.py",
    )
    selected = {str(item["id"]) for item in ci_impact.applicable_obligations(obligations, changed)}
    authored = {item for item in selected if not item.startswith(ci_impact.DERIVED_OBLIGATION_PREFIX)}
    assert authored == {
        "PO-575-A",
        "PO-575-B",
        "PO-575-C",
        "PO-575-D",
        "PO-575-E",
        "PO-575-F",
        "PO-587-ONCHAIN-EVIDENCE-PARITY",
    }
    # The same files are guard implementations: their registered families are
    # enforced by derived obligations in addition to the authored PO-575 proof.
    assert any(item.startswith(ci_impact.DERIVED_OBLIGATION_PREFIX) for item in selected)


def test_missing_focused_test_fails_closed_in_bound_record(tmp_path: Path) -> None:
    """A missing selector exits zero under pytest but must not count as proof."""
    (tmp_path / "README.md").write_text("clean exact content\n", encoding="utf-8")
    subprocess.run(("git", "init", "-q"), cwd=tmp_path, check=True)
    subprocess.run(("git", "add", "README.md"), cwd=tmp_path, check=True)
    subprocess.run(
        ("git", "-c", "user.email=test@example.invalid", "-c", "user.name=test", "commit", "-qm", "fixture"),
        cwd=tmp_path,
        check=True,
    )
    missing = (
        {
            "id": "PO-MISSING",
            "changed_paths": ["src/hunter/discovery/engine.py"],
            "selectors": ["tests/test_does_not_exist.py::test_missing"],
        },
    )
    record, code = ci_impact.execute_obligations(tmp_path, missing, cwd=tmp_path)
    assert code == 2
    assert record["outcome"] == "blocked"
    assert "focused test selectors are missing" in record["error"]
    assert record["trusted_proof"] is False
    assert record["evidence_digest"] == ci_impact.evidence_digest(
        {key: value for key, value in record.items() if key != "evidence_digest"}
    )


def _committed_fixture_repo(tmp_path: Path, test_source: str) -> Path:
    """Create a clean committed repository containing one focused test."""
    (tmp_path / "README.md").write_text("fixture\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_focused.py").write_text(test_source, encoding="utf-8")
    subprocess.run(("git", "init", "-q"), cwd=tmp_path, check=True)
    subprocess.run(("git", "add", "."), cwd=tmp_path, check=True)
    subprocess.run(
        ("git", "-c", "user.email=test@example.invalid", "-c", "user.name=test", "commit", "-qm", "fixture"),
        cwd=tmp_path,
        check=True,
    )
    return tmp_path


def _assert_digest_describes_final_record(record: dict[str, Any]) -> None:
    assert record["evidence_digest"] == ci_impact.evidence_digest(
        {key: value for key, value in record.items() if key != "evidence_digest"}
    )


def test_skipped_focused_test_is_blocked_in_bound_record(tmp_path: Path) -> None:
    """A skipped selector exits zero under pytest but must not count as proof."""
    fixture = _committed_fixture_repo(
        tmp_path,
        "import pytest\n\ndef test_focused() -> None:\n    pytest.skip('not executed')\n",
    )
    obligations = (
        {
            "id": "PO-SKIP",
            "changed_paths": ["src/hunter/discovery/providers.py"],
            "selectors": ["tests/test_focused.py::test_focused"],
        },
    )
    record, code = ci_impact.execute_obligations(fixture, obligations, cwd=fixture)
    assert code != 0
    assert record["outcome"] == "blocked"
    assert "skipped" in record["error"]
    assert record["test_inputs"][0]["skipped"] == 1
    assert record["trusted_proof"] is False
    _assert_digest_describes_final_record(record)


def test_executed_focused_test_digest_describes_final_record(tmp_path: Path) -> None:
    """The emitted digest must cover the final execution record exactly once."""
    fixture = _committed_fixture_repo(
        tmp_path,
        "def test_focused() -> None:\n    assert True\n",
    )
    obligations = (
        {
            "id": "PO-EXEC",
            "changed_paths": ["src/hunter/discovery/providers.py"],
            "selectors": ["tests/test_focused.py::test_focused"],
        },
    )
    record, code = ci_impact.execute_obligations(fixture, obligations, cwd=fixture)
    assert code == 0
    assert record["outcome"] == "passed"
    assert record["test_inputs"][0]["tests"] == 1
    assert record["test_inputs"][0]["skipped"] == 0
    assert record["trusted_proof"] is False
    _assert_digest_describes_final_record(record)


def _review_for_family_evidence(evidence: str) -> dict[str, Any]:
    changes = (ingress.ConnectorFileChange("modified", "src/hunter/onchain/evidence.py", "", "a" * 40),)
    claims = review.build_claims(
        issue="575",
        base_ref="main",
        base_sha="b" * 40,
        changes=changes,
        acceptance_criteria=(
            {
                "id": "AC-1",
                "criterion": "surface-bound observations keep distinct signed identities",
                "verdict": "satisfied",
                "evidence": evidence,
            },
        ),
        defect_families=({"family": "DFF-087", "outcome": "clear", "evidence": evidence},),
        findings=(),
        adversarial_dimensions=tuple(review.REQUIRED_ADVERSARIAL_DIMENSIONS),
    )
    return review.document_for(claims)


def _real_families() -> tuple[dict[str, Any], ...]:
    families, error = review.load_families(ROOT / "docs" / "DEFECT_REGISTRY.json")
    assert not error, error
    return families


def _canonical_family(family_id: str) -> tuple[dict[str, Any], ...]:
    return tuple(item for item in _real_families() if item["id"] == family_id)


def test_prompt_digest_or_selected_rules_digest_is_not_execution_evidence() -> None:
    """Manual adoption prose, prompt SHA and selected-rules SHA are assertions, not proof."""
    for evidence in (
        "prompt_sha256=" + "0" * 64,
        "selected_prevention_rules_sha256=" + "1" * 64,
        "manual OpenCode session swept DFF-087 and found it clear",
    ):
        verdict = review.verify_claims(
            _review_for_family_evidence(evidence),
            base_sha="b" * 40,
            changes=(ingress.ConnectorFileChange("modified", "src/hunter/onchain/evidence.py", "", "a" * 40),),
            families=_canonical_family("DFF-087"),
            require_authority=False,
        )
        assert verdict.ok is False, evidence
        assert "committed regression selector" in verdict.reason


def test_committed_regression_selector_names_satisfies_the_evidence_shape() -> None:
    selector = "tests/test_issue_575_preventive_obligations.py::test_case_a_surface_bound_signature_identity_collision"
    changes = (ingress.ConnectorFileChange("modified", "src/hunter/onchain/evidence.py", "", "a" * 40),)
    verdict = review.verify_claims(
        _review_for_family_evidence("executed " + selector + " against exact HEAD"),
        base_sha="b" * 40,
        changes=changes,
        families=_canonical_family("DFF-087"),
        require_authority=False,
    )
    assert verdict.ok is True, verdict.reason


EXPECTED_PO575 = {
    "PO-575-D": "DFF-073",
    "PO-575-E": "DFF-064",
    "PO-575-F": "DFF-075",
    "PO-575-A": "DFF-087",
    "PO-575-B": "DFF-088",
    "PO-575-C": "DFF-089",
    "PO-575-NATIVE": "DFF-090",
    "PO-575-RECEIPT": "DFF-075",
    "PO-575-ORIGINAL-THREAD": "DFF-060",
    "PO-575-MUTATION": "DFF-091",
}


def _assert_preventive_registry_contract(
    obligations: tuple[dict[str, Any], ...],
    families: tuple[dict[str, Any], ...],
    root: Path = ROOT,
) -> None:
    """Every PO-575 obligation stays registered and every obligation is well-formed.

    Completeness is a subset check, not an exact-set assertion: a later issue may
    legitimately extend the registry (e.g. PO-794-RED-TO-NORMAL) without weakening
    the PO-575 contract, while dropping any PO-575 obligation still fails closed.
    Each obligation -- present or future -- must map to a committed family whose
    regression evidence and changed-path scope actually cover its executable
    selectors, so an extension cannot smuggle in unexecutable preventive proof.
    """
    family_by_id = {str(item["id"]): item for item in families}
    obligation_ids = {obligation["id"] for obligation in obligations}
    assert set(EXPECTED_PO575) <= obligation_ids, "every PO-575 obligation must remain registered"
    for obligation in obligations:
        family_ids = obligation["families"]
        if obligation["id"] in EXPECTED_PO575:
            assert EXPECTED_PO575[obligation["id"]] in family_ids, obligation
        requirements, requirement_error = ws.preventive_selector_requirements(family_ids, root)
        assert not requirement_error, requirement_error
        union_regression = set()
        union_scopes = set()
        union_requirements = set()
        for family_id in family_ids:
            family = family_by_id[family_id]
            union_regression.update(family["regression_evidence"])
            union_scopes.update(family["applicability"]["changed_paths"])
            union_requirements.update(requirements[family_id])
        assert set(obligation["selectors"]) <= union_regression, obligation
        assert any(
            ci_impact.path_matches_scope_entry(path, scope)
            for path in obligation["changed_paths"]
            for scope in union_scopes
        ), obligation
        assert set(obligation["selectors"]) <= union_requirements, obligation


def test_real_registry_preventive_selector_evidence_is_required() -> None:
    """Every real obligation maps to a committed family and its executable selector."""
    obligations, error = ci_impact.load_obligations(ROOT)
    assert not error, error
    families = _real_families()
    _assert_preventive_registry_contract(obligations, families)

    required = review.applicable_family_ids(families, ("src/hunter/onchain/evidence.py",))
    assert "DFF-087" in required
    prose = review.verify_claims(
        _review_for_family_evidence("manual OpenCode session swept DFF-087 and found it clear"),
        base_sha="b" * 40,
        changes=(ingress.ConnectorFileChange("modified", "src/hunter/onchain/evidence.py", "", "a" * 40),),
        families=_canonical_family("DFF-087"),
        require_authority=False,
    )
    assert prose.ok is False
    assert "committed regression selector" in prose.reason


def test_preventive_registry_supports_future_extensions_without_dropping_po575(tmp_path: Path) -> None:
    """A legitimate registry extension is accepted; dropping a PO-575 obligation is not.

    Regression for the recurring defect where the completeness check asserted the
    global obligation set equals exactly the PO-575 set, so adding a later issue's
    obligation (PO-794-RED-TO-NORMAL) failed the test instead of being validated.
    """
    payload = json.loads((ROOT / "docs" / "DEFECT_REGISTRY.json").read_text(encoding="utf-8"))
    obligations = payload["preventive_obligations"]
    extension = {**obligations[0], "id": "PO-900-FUTURE"}
    (tmp_path / "docs").mkdir()
    registry = tmp_path / "docs" / "DEFECT_REGISTRY.json"

    payload["preventive_obligations"] = [*obligations, extension]
    registry.write_text(json.dumps(payload), encoding="utf-8")
    module = importlib.import_module("hunter_workflow_state")
    loaded, error = module.load_preventive_obligations(tmp_path)
    assert not error, error
    families = _real_families()
    ids = {obligation["id"] for obligation in loaded}
    assert set(EXPECTED_PO575) <= ids
    assert "PO-900-FUTURE" in ids
    _assert_preventive_registry_contract(loaded, families, tmp_path)

    payload["preventive_obligations"] = [item for item in obligations if item["id"] != "PO-575-A"]
    registry.write_text(json.dumps(payload), encoding="utf-8")
    reduced, reduced_error = module.load_preventive_obligations(tmp_path)
    assert not reduced_error, reduced_error
    with pytest.raises(AssertionError):
        _assert_preventive_registry_contract(reduced, families, tmp_path)


def test_unknown_preventive_family_mapping_fails_closed(tmp_path: Path) -> None:
    """An obligation naming a family outside the canonical registry is unusable."""
    payload = json.loads((ROOT / "docs" / "DEFECT_REGISTRY.json").read_text(encoding="utf-8"))
    payload["preventive_obligations"][0]["families"] = ["DFF-999"]
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DEFECT_REGISTRY.json").write_text(json.dumps(payload), encoding="utf-8")
    module = importlib.import_module("hunter_workflow_state")
    obligations, error = module.load_preventive_obligations(tmp_path)
    assert obligations == ()
    assert "unknown family DFF-999" in error
    requirements, requirement_error = module.preventive_selector_requirements(("DFF-999",), tmp_path)
    assert requirements == {}
    assert "unknown family DFF-999" in requirement_error


def test_unscoped_manual_entry_without_registry_obligations_fails_closed(tmp_path: Path) -> None:
    """A plain manual session has no scoped obligation data and cannot opt out."""
    payload = json.loads((ROOT / "docs" / "DEFECT_REGISTRY.json").read_text(encoding="utf-8"))
    payload.pop("preventive_obligations")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DEFECT_REGISTRY.json").write_text(json.dumps(payload), encoding="utf-8")
    module = importlib.import_module("hunter_workflow_state")
    obligations, error = module.load_preventive_obligations(tmp_path)
    assert obligations == ()
    assert "preventive_obligations" in error
