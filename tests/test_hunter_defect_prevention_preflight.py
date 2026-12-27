from __future__ import annotations

import json

import hunter_defect_prevention_preflight as prevention


def test_current_defect_prevention_lifecycle_is_valid() -> None:
    assert prevention.validate_defect_prevention_lifecycle() == []


def test_legacy_guarded_is_not_treated_as_prevented() -> None:
    lifecycle = json.loads(prevention.LIFECYCLE_PATH.read_text(encoding="utf-8"))
    assert lifecycle["legacy_status_semantics"]["guarded"] == "detected"
    assert lifecycle["stages"][-1] == "prevented"


def test_prh_007_has_local_hosted_merge_and_recurrence_evidence() -> None:
    lifecycle = json.loads(prevention.LIFECYCLE_PATH.read_text(encoding="utf-8"))
    evidence = lifecycle["explicit_enforcement"]["PRH-007"]
    assert evidence["state"] == "prevented"
    for field in prevention.REQUIRED_ENFORCEMENT_FIELDS:
        assert isinstance(evidence[field], str)
        assert evidence[field].strip()


def test_prevented_state_requires_all_enforcement_evidence(monkeypatch, tmp_path) -> None:
    registry = {"defects": [{"id": "X-001", "status": "guarded"}]}
    lifecycle = {
        "version": 1,
        "stages": list(prevention.EXPECTED_STAGES),
        "legacy_status_semantics": {"guarded": "detected"},
        "explicit_enforcement": {
            "X-001": {
                "state": "prevented",
                "local": "hook",
                "hosted": "ci",
                "merge": "",
                "recurrence": "escalate",
            }
        },
    }
    registry_path = tmp_path / "registry.json"
    lifecycle_path = tmp_path / "lifecycle.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    lifecycle_path.write_text(json.dumps(lifecycle), encoding="utf-8")
    monkeypatch.setattr(prevention, "REGISTRY_PATH", registry_path)
    monkeypatch.setattr(prevention, "LIFECYCLE_PATH", lifecycle_path)

    errors = prevention.validate_defect_prevention_lifecycle()

    assert any("requires non-empty merge evidence" in error for error in errors)


def test_unknown_legacy_status_fails_closed(monkeypatch, tmp_path) -> None:
    registry = {"defects": [{"id": "X-001", "status": "mystery"}]}
    lifecycle = {
        "version": 1,
        "stages": list(prevention.EXPECTED_STAGES),
        "legacy_status_semantics": {"guarded": "detected"},
        "explicit_enforcement": {},
    }
    registry_path = tmp_path / "registry.json"
    lifecycle_path = tmp_path / "lifecycle.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    lifecycle_path.write_text(json.dumps(lifecycle), encoding="utf-8")
    monkeypatch.setattr(prevention, "REGISTRY_PATH", registry_path)
    monkeypatch.setattr(prevention, "LIFECYCLE_PATH", lifecycle_path)

    errors = prevention.validate_defect_prevention_lifecycle()

    assert "legacy registry status has no prevention semantics: mystery" in errors


def _validate_registry(monkeypatch, tmp_path, defects) -> list[str]:
    registry = {"defects": defects}
    lifecycle = {
        "version": 1,
        "stages": list(prevention.EXPECTED_STAGES),
        "legacy_status_semantics": {"guarded": "detected"},
        "explicit_enforcement": {},
    }
    registry_path = tmp_path / "registry.json"
    lifecycle_path = tmp_path / "lifecycle.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    lifecycle_path.write_text(json.dumps(lifecycle), encoding="utf-8")
    monkeypatch.setattr(prevention, "REGISTRY_PATH", registry_path)
    monkeypatch.setattr(prevention, "LIFECYCLE_PATH", lifecycle_path)

    return prevention.validate_defect_prevention_lifecycle()


def test_defect_selector_must_point_at_an_existing_test(monkeypatch, tmp_path) -> None:
    """A defect may not cite a regression test file or symbol that does not exist."""
    errors = _validate_registry(
        monkeypatch,
        tmp_path,
        [{"id": "X-001", "status": "guarded", "test": "tests/test_does_not_exist.py::test_nothing"}],
    )
    assert any("test selector" in error and "X-001" in error for error in errors)


def test_defect_selector_symbol_must_exist_in_the_module(monkeypatch, tmp_path) -> None:
    errors = _validate_registry(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "X-001",
                "status": "guarded",
                "test": "tests/test_hunter_defect_prevention_preflight.py::test_a_symbol_that_is_not_here",
            }
        ],
    )
    assert any("test selector" in error and "X-001" in error for error in errors)


def test_defect_selector_accepts_the_explicit_unverified_placeholder(monkeypatch, tmp_path) -> None:
    errors = _validate_registry(
        monkeypatch,
        tmp_path,
        [{"id": "X-001", "status": "open", "test": prevention.UNVERIFIED_DEFECT_SELECTOR}],
    )
    assert not any("test selector" in error for error in errors)


def test_defect_selector_accepts_multiple_resolvable_targets(monkeypatch, tmp_path) -> None:
    errors = _validate_registry(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "X-001",
                "status": "guarded",
                "test": (
                    "tests/test_hunter_defect_prevention_preflight.py::"
                    "test_current_defect_prevention_lifecycle_is_valid; "
                    "tests/test_hunter_defect_prevention_preflight.py::test_legacy_guarded_is_not_treated_as_prevented"
                ),
            }
        ],
    )
    assert not any("test selector" in error for error in errors)


def test_532_directional_validation_config_and_hash_pin(tmp_path, monkeypatch):
    import hashlib

    import hunter_defect_prevention_preflight as guard

    trusted = tmp_path / "trusted"
    candidate = tmp_path / "candidate"
    trusted.mkdir()
    candidate.mkdir()
    baseline = (
        '[tool.ruff]\nline-length=120\ntarget-version="py311"\nextend-exclude=["legacy"]\n'
        '[tool.ruff.lint]\nselect=["E","F"]\nignore=["E501"]\n'
        '[tool.black]\nline-length=120\ntarget-version=["py311"]\nextend-exclude="legacy"\n'
        '[tool.mypy]\npython_version="3.11"\nfiles=["src","tests","scripts"]\n'
        'exclude="legacy"\nwarn_unused_configs=true\ndisable_error_code=["arg-type"]\n'
        '[tool.pytest.ini_options]\npythonpath=["src","scripts"]\ntestpaths=["tests"]\n'
    )
    (trusted / "pyproject.toml").write_text(baseline)
    path = candidate / "pyproject.toml"

    path.write_text(
        baseline.replace("line-length=120", "line-length=100")
        .replace('select=["E","F"]', 'select=["E","F","I"]')
        .replace('disable_error_code=["arg-type"]', "disable_error_code=[]")
    )
    assert guard.validate_candidate_tool_configuration(candidate, trusted_root=trusted) == []

    for weakened in (
        baseline.replace('select=["E","F"]', 'select=["E"]'),
        baseline.replace("line-length=120", "line-length=150"),
        baseline.replace("warn_unused_configs=true", "warn_unused_configs=false"),
        baseline.replace('files=["src","tests","scripts"]', 'files=["src"]'),
        baseline.replace('testpaths=["tests"]', 'testpaths=["src"]'),
    ):
        path.write_text(weakened)
        assert guard.validate_candidate_tool_configuration(candidate, trusted_root=trusted)

    relaxation = baseline.replace("line-length=120", "line-length=130")
    path.write_text(relaxation)
    assert guard.validate_candidate_tool_configuration(candidate, trusted_root=trusted)
    pin = hashlib.sha256(relaxation.encode()).hexdigest()
    monkeypatch.setattr(guard, "TRUSTED_CONFIG_RELAXATION_SHA256", frozenset({pin}))
    assert guard.validate_candidate_tool_configuration(candidate, trusted_root=trusted) == []
    path.write_text(relaxation.replace("line-length=130", "line-length=140"))
    assert guard.validate_candidate_tool_configuration(candidate, trusted_root=trusted)
    # Reverse rollback: restore original config under the pinned validator,
    # then remove the pin under the original configuration.
    path.write_text(baseline)
    assert guard.validate_candidate_tool_configuration(candidate, trusted_root=trusted) == []
    monkeypatch.setattr(guard, "TRUSTED_CONFIG_RELAXATION_SHA256", frozenset())
    assert guard.validate_candidate_tool_configuration(candidate, trusted_root=trusted) == []


def test_532_unknown_config_and_side_file_fail_closed(tmp_path):
    import hunter_defect_prevention_preflight as guard

    trusted = tmp_path / "trusted"
    candidate = tmp_path / "candidate"
    trusted.mkdir()
    candidate.mkdir()
    base = "[tool.ruff]\nline-length=120\n"
    (trusted / "pyproject.toml").write_text(base)
    (candidate / "pyproject.toml").write_text(base + "unknown_key=true\n")
    assert "unclassified" in str(guard.validate_candidate_tool_configuration(candidate, trusted_root=trusted))
    (candidate / "pyproject.toml").write_text(base)
    (candidate / ".ruff.toml").write_text("exclude=['src']\n")
    assert "unregistered" in str(guard.validate_candidate_tool_configuration(candidate, trusted_root=trusted))


def test_532_native_learning_handoff_does_not_import_writer_authority() -> None:
    """The actual native-event authority closure must stay within the existing protected floor."""
    import ast
    import inspect

    import hunter_canonicalization_candidate_pr as writer
    import hunter_issue_agent_lifecycle as lifecycle
    import hunter_readiness_handoff as handoff

    policy = json.loads((prevention.ROOT / "docs/CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    grant = policy["connector_write_ingress"]
    derived, errors = prevention._authority_closure()
    assert errors == []
    missing = [
        path
        for path in derived
        if not any(prevention.path_matches_scope_entry(path, entry) for entry in grant["root_of_trust_paths"])
    ]
    assert missing == []
    assert "scripts/hunter_readiness_handoff.py" in derived
    assert "scripts/hunter_canonicalization_candidate_pr.py" not in derived
    assert "scripts/hunter_push.py" not in derived
    assert "scripts/hunter_canonicalize_learning.py" not in derived

    # Both previous APIs and the native consumer use one pure verifier; no
    # alternate schema or model/provider authority is introduced.
    for name in ("make_handoff", "_verify_handoff", "_object", "_observations", "CanonicalizationCandidatePrError"):
        assert getattr(writer, name) is getattr(handoff, name)
    native = ast.parse(inspect.getsource(lifecycle.native_learning_target))
    assert not any(
        alias.name == "hunter_canonicalization_candidate_pr"
        for node in ast.walk(native)
        if isinstance(node, ast.Import)
        for alias in node.names
    )
    for name in ("make_handoff", "_verify_handoff", "_object", "_observations"):
        function = getattr(handoff, name)
        assert function.__module__ == handoff.__name__
        assert not any(
            isinstance(node, ast.Name) and node.id in {"subprocess", "os", "sys", "api", "writer"}
            for node in ast.walk(ast.parse(inspect.getsource(function)))
        )
