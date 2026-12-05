from __future__ import annotations

import json

import pytest

from hunter.cli import main
from hunter.market_validation import shadow_runtime


@pytest.fixture
def operator_profile(tmp_path, monkeypatch):
    folder = tmp_path.resolve() / ".hunter-trust"
    folder.mkdir(mode=0o700)
    trust_dir = folder / "membership-v1"
    trust_dir.mkdir(mode=0o700)
    profile = trust_dir / "shadow-runtime.json"
    monkeypatch.setattr(shadow_runtime, "_operator_profile_path", lambda: profile)
    trust = trust_dir / "pinned.json"
    trust.write_text(
        json.dumps(
            {
                "schema_version": "hunter-membership-trust-v1",
                "provisioned": True,
                "repository": "example/hunter",
                "evidence_public_key": "11" * 32,
                "anchor_public_key": "22" * 32,
            }
        ),
        encoding="utf-8",
    )
    trust.chmod(0o600)
    config = {
        "schema_version": "hunter-shadow-runtime-v1",
        "shadow_trust": str(trust),
        "ruleset_id": 1,
        "ruleset_updated_at": "2026-01-01T00:00:00Z",
    }
    for key in ("discovery_config", "registry_db", "membership_db"):
        file = trust_dir / key
        file.touch(mode=0o600)
        config[key] = str(file)
    profile.touch(mode=0o600)
    profile.write_text(json.dumps(config), encoding="utf-8")
    return profile, config


def test_shadow_uses_only_operator_provisioned_inputs(operator_profile):
    _, config = operator_profile
    prepared = shadow_runtime._load_operator_inputs()
    assert prepared.trust.repository == "example/hunter"
    assert str(prepared.membership_db) == config["membership_db"]
    assert str(prepared.registry_db) == config["registry_db"]
    assert str(prepared.discovery_config) == config["discovery_config"]


def test_shadow_cli_refuses_caller_selected_files(operator_profile):
    with pytest.raises(SystemExit) as exc:
        main(["market-validation", "shadow", "--shadow-trust", "unapproved.json"])
    assert exc.value.code == 2
    assert main(["market-validation", "--market-validation-config", "unapproved.yaml", "shadow"]) == 2


def test_shadow_refuses_operator_profile_without_private_permissions(operator_profile):
    profile, _ = operator_profile
    profile.chmod(0o644)
    with pytest.raises(ValueError, match="protected regular operator file"):
        shadow_runtime._load_operator_inputs()


def test_shadow_requires_canonical_regular_profile_inputs(operator_profile):
    profile, doc = operator_profile
    doc["registry_db"] = str(profile.parent)
    profile.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="protected regular operator file"):
        shadow_runtime._load_operator_inputs()


def test_native_proof_paths_are_private_digest_paths(operator_profile):
    profile, doc = operator_profile
    directory = profile.parent / "native"
    directory.mkdir(mode=0o700)
    doc["native_proof_directory"] = str(directory)
    profile.write_text(json.dumps(doc), encoding="utf-8")
    prepared = shadow_runtime._load_operator_inputs()
    assert prepared.native_proof_directory == directory
    digest = "a" * 64
    real = directory / "real.json"
    real.write_bytes(b"fixture")
    real.chmod(0o600)
    (directory / (digest + ".json")).symlink_to(real)
    assert shadow_runtime._read_native_proof(directory, digest) is None
    assert shadow_runtime._read_native_proof(directory, "../real") is None
    real.rename(directory / ("b" * 64 + ".json"))
    assert shadow_runtime._read_native_proof(directory, "b" * 64) == b"fixture"
    directory.chmod(0o755)
    with pytest.raises(ValueError, match="not private"):
        shadow_runtime._load_operator_inputs()
