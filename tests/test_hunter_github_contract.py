"""HGCC-1 read-only contract observation and shared agent push seam."""

from pathlib import Path

import hunter_github_contract as hgcc
import pytest


def test_observes_active_rulesets_and_required_checks():
    def get(path):
        if "?includes_parents=true" in path:
            return [{"id": 1, "enforcement": "active"}, {"id": 2, "enforcement": "disabled"}]
        if path.endswith("/1"):
            return {
                "name": "Protect main",
                "bypass_actors": [],
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": "Quality Gates"}]},
                    }
                ],
            }
        raise AssertionError(path)

    contract = hgcc.observe_contract("fafa33/Project-Hunter", get=get)
    assert contract["rulesets"][0]["rules"][0]["parameters"]["required_status_checks"][0]["context"] == "Quality Gates"
    assert len(contract["rulesets"]) == 1


@pytest.mark.parametrize("response", [{}, None, "bad", []])
def test_fails_closed_on_missing_rulesets(response):
    with pytest.raises(ValueError):
        hgcc.observe_contract("fafa33/Project-Hunter", get=lambda _path: response)


def test_every_agent_push_uses_same_contract_boundary():
    script = (Path(__file__).resolve().parents[1] / "scripts/hunter_pre_push.py").read_text()
    assert '"scripts/hunter_github_contract.py"' in script
    assert "contract_check.returncode" in script
    assert "HGCC-1 contract unavailable" in script


def test_trusted_publisher_checks_contract_even_without_local_hook():
    source = (Path(__file__).resolve().parents[1] / "scripts/hunter_issue_agent_lifecycle.py").read_text()
    publisher = source.split("def cmd_publish(", 1)[1].split("\ndef cmd_candidate_gate(", 1)[0]
    # The publisher observes the live contract through its dedicated read-only helper, before it publishes anything.
    assert "_observe_hgcc_contract(" in publisher
    assert publisher.index("_observe_hgcc_contract(") < publisher.index("roles.run_publisher(")
    helper = source.split("def _observe_hgcc_contract(", 1)[1].split("\ndef cmd_publish(", 1)[0]
    assert "hunter_github_contract.py" in helper and "PUBLICATION_UNAVAILABLE" in helper
    # No fallback credential by construction: outside its docstring the helper names neither the runner token nor the
    # publisher push token (neither as a string nor as the constant that holds it).
    import ast

    function = ast.parse("def _observe_hgcc_contract(" + helper).body[0]
    body = function.body[1:] if isinstance(function.body[0].value, ast.Constant) else function.body  # type: ignore[attr-defined]
    named = {node.value for statement in body for node in ast.walk(statement) if isinstance(node, ast.Constant)} | {
        node.id for statement in body for node in ast.walk(statement) if isinstance(node, ast.Name)
    }
    assert not named & {
        "GITHUB_TOKEN",
        "GH_TOKEN_FALLBACK",
        "PUSH_TOKEN_ENV",
        "HUNTER_ISSUE_AGENT_PUBLISHER_PUSH_TOKEN",
    }


def test_required_check_identity_and_success():
    contract = {
        "rulesets": [
            {
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {
                            "required_status_checks": [{"context": "Quality Gates", "integration_id": 15368}]
                        },
                    }
                ]
            }
        ]
    }
    valid = [{"id": 7, "name": "Quality Gates", "status": "completed", "conclusion": "success", "app": {"id": 15368}}]
    assert hgcc.verify_required_checks(contract, valid)[0]
    assert not hgcc.verify_required_checks(contract, [{**valid[0], "app": {"id": 42}}])[0]
    assert not hgcc.verify_required_checks(contract, [{**valid[0], "conclusion": "failure"}])[0]
    assert not hgcc.verify_required_checks(contract, [valid[0], {**valid[0], "id": 8, "conclusion": "failure"}])[0]


def test_conflicting_required_check_publishers_rejected():
    contract = {
        "rulesets": [
            {
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {
                            "required_status_checks": [
                                {"context": "CodeQL", "integration_id": 1},
                                {"context": "CodeQL", "integration_id": 2},
                            ]
                        },
                    }
                ]
            }
        ]
    }
    with pytest.raises(ValueError):
        hgcc.required_checks(contract)


def test_hgcc_remains_at_pre_push_boundary_not_hosted_readiness():
    root = Path(__file__).resolve().parents[1]
    pre_push = (root / "scripts/hunter_pre_push.py").read_text()
    readiness = (root / "scripts/hunter_merge_readiness_v2.py").read_text()
    assert '"scripts/hunter_github_contract.py"' in pre_push
    assert "_hgcc_hosted_verdict" not in readiness
    assert "observe_contract(" in readiness  # Owner merge boundary still verifies live contract.


def test_ruleset_inventory_paginates_and_includes_later_required_checks():
    calls = []

    def get(path):
        calls.append(path)
        if "&page=1" in path:
            return [{"id": i, "enforcement": "disabled"} for i in range(1, 101)]
        if "&page=2" in path:
            return [{"id": 101, "enforcement": "active"}]
        if path.endswith("/101"):
            return {
                "name": "later",
                "bypass_actors": [],
                "target": "branch",
                "conditions": {"ref_name": {"include": ["main"], "exclude": []}},
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": "Late Check"}]},
                    }
                ],
            }
        raise AssertionError(path)

    contract = hgcc.observe_contract("fafa33/Project-Hunter", get=get)
    assert "page=2" in calls[1]
    assert "Late Check" in hgcc.required_checks(contract, target_ref="refs/heads/main")


@pytest.mark.parametrize("selector", ["main", "refs/heads/main", "~DEFAULT_BRANCH"])
def test_main_ruleset_selectors_are_normalized(selector):
    rule = {
        "target": "branch",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": [selector], "exclude": []}},
        "rules": [
            {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "main-only"}]}}
        ],
    }
    assert "main-only" in hgcc.required_checks({"rulesets": [rule]}, target_ref="refs/heads/main")
    assert hgcc.required_checks({"rulesets": [rule]}, target_ref="refs/heads/release") == {}


def test_main_exclusion_selectors_are_honored():
    rule = {
        "target": "branch",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["~ALL"], "exclude": ["~DEFAULT_BRANCH"]}},
        "rules": [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "other"}]}}],
    }
    assert hgcc.required_checks({"rulesets": [rule]}, target_ref="refs/heads/main") == {}
    assert "other" in hgcc.required_checks({"rulesets": [rule]}, target_ref="refs/heads/release")


def test_cli_ruleset_read_refuses_anonymous_session(monkeypatch):
    from subprocess import CompletedProcess

    calls = []

    def run(command, **kwargs):
        calls.append(tuple(command))
        return CompletedProcess(command, 1, "", "not authenticated")

    monkeypatch.setattr(hgcc.subprocess, "run", run)
    with pytest.raises(ValueError, match="Authenticated GitHub"):
        hgcc.github_get("repos/fafa33/Project-Hunter/rulesets")
    assert calls == [("gh", "auth", "token")]


def test_excluding_only_required_context_fails_closed():
    contract = {
        "rulesets": [
            {
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": "Hunter Merge Readiness"}]},
                    }
                ]
            }
        ]
    }
    ok, reason = hgcc.verify_required_checks(
        contract,
        [{"id": 1, "name": "Hunter Merge Readiness", "status": "completed", "conclusion": "success"}],
        exclude_context="Hunter Merge Readiness",
    )
    assert not ok
    assert "No independent" in reason


@pytest.mark.parametrize("bypass", [None, [{"actor_id": 1}], "invalid"])
def test_applicable_main_ruleset_requires_no_bypass_actors(bypass):
    ruleset = {
        "target": "branch",
        "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
        "rules": [
            {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "Quality Gates"}]}}
        ],
    }
    if bypass is not None:
        ruleset["bypass_actors"] = bypass
    with pytest.raises(ValueError, match="bypass actors"):
        hgcc.required_checks({"rulesets": [ruleset]}, target_ref="refs/heads/main")


def test_required_codeql_is_selected_by_exact_head_and_pinned_publisher_before_latest():
    h = "a" * 40
    checks = {
        "rulesets": [
            {
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": "CodeQL", "integration_id": 15368}]},
                    }
                ]
            }
        ]
    }
    current = {
        "id": 1,
        "name": "CodeQL",
        "head_sha": h,
        "status": "completed",
        "conclusion": "success",
        "app": {"id": 15368},
    }
    foreign = {**current, "id": 20, "app": {"id": 57789}}
    older_head = {**current, "id": 30, "head_sha": "b" * 40}
    assert hgcc.verify_required_checks(checks, [current, foreign, older_head], expected_head=h)[0]
    assert not hgcc.verify_required_checks(checks, [foreign, older_head], expected_head=h)[0]
    later_red = {**current, "id": 10, "conclusion": "failure"}
    assert not hgcc.verify_required_checks(checks, [current, later_red, foreign], expected_head=h)[0]
    assert not hgcc.verify_required_checks(checks, [current, later_red | {"id": 1}], expected_head=h)[0]


def test_readiness_requires_official_publication_even_with_a_pinned_check():
    head = "a" * 40
    name = "Hunter Merge Readiness"
    app = 15368
    contract = {
        "rulesets": [
            {
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": name, "integration_id": app}]},
                    }
                ]
            }
        ]
    }
    status = {"id": 5, "context": name, "state": "success"}
    check = {
        "id": 1,
        "name": name,
        "head_sha": head,
        "app": {"id": app},
        "status": "completed",
        "conclusion": "success",
    }

    def verify(rows, provenance=None, sha=head):
        return hgcc.verify_required_checks(
            contract, [check], statuses=rows, expected_head=sha, readiness_provenance=provenance
        )[0]

    assert not verify([status])
    assert not verify([], lambda *_: True)
    assert not verify([status], lambda *_: True, None)
    assert verify([status], lambda row, publisher: row == status and publisher == app)
    assert not verify([status, status], lambda *_: True)
    assert not verify([status, status | {"id": 6, "state": "failure"}], lambda *_: True)


@pytest.mark.parametrize(
    ("tool", "threshold", "alerts", "expected"),
    [
        ("CodeQL", "high_or_higher", "errors", True),
        ("CodeQL", "medium_or_higher", "errors_and_warnings", True),
        ("CodeQL", "critical", "errors", False),
        ("CodeQL", "high_or_higher", "none", False),
        ("other", "high_or_higher", "errors", False),
    ],
)
def test_532_native_code_scanning_policy_not_a_status_pin(tool, threshold, alerts, expected):
    contract = {
        "rulesets": [
            {
                "target": "branch",
                "bypass_actors": [],
                "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
                "rules": [
                    {
                        "type": "code_scanning",
                        "parameters": {
                            "code_scanning_tools": [
                                {"tool": tool, "security_alerts_threshold": threshold, "alerts_threshold": alerts}
                            ]
                        },
                    }
                ],
            }
        ]
    }
    assert hgcc.native_codeql_required(contract, target_ref="refs/heads/main") is expected
