from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT = Path("scripts/hunter_collect_sonar_observations.py")
spec = importlib.util.spec_from_file_location("sonar_observations", SCRIPT)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

HEAD = "a" * 40
BASE = "b" * 40


def getter(*, sha=HEAD, issues=None, total=None):
    issue_list = [] if issues is None else issues

    def get(url: str):
        if "project_pull_requests" in url:
            return {"pullRequests": [{"key": "494", "commit": {"sha": sha}}]}
        if "measures/component_tree" in url:
            return {
                "components": [
                    {
                        "key": "fafa33_Project-Hunter:src/x.py",
                        "measures": [{"metric": "new_duplicated_lines", "periods": [{"value": "33"}]}],
                    }
                ]
            }
        if "measures/component" in url:
            return {
                "component": {
                    "measures": [
                        {"metric": "new_duplicated_lines_density", "periods": [{"value": "0.0"}]},
                        {"metric": "new_duplicated_lines", "periods": [{"value": "0"}]},
                    ]
                }
            }
        resolved = "resolved=true" in url
        selected = [
            issue
            for issue in issue_list
            if (isinstance(issue, dict) and issue.get("issueStatus") == "FIXED") == resolved
        ]
        return {"issues": selected, "total": len(selected) if total is None or resolved else total}

    return get


def test_exact_head_clean_analysis_is_available_but_non_authoritative():
    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=getter())
    assert rows[0]["availability"] == "available"
    assert rows[0]["classification"] is None
    assert rows[0]["event_id"] == f"sonar-clean-{HEAD}"


def test_stale_sonar_analysis_degrades_to_unavailable():
    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=getter(sha="c" * 40))
    assert rows[0]["availability"] == "unavailable"
    assert "exact-head" in rows[0]["message"]


def test_raw_sonar_issue_never_assigns_defect_authority():
    issue = {
        "key": "abc",
        "rule": "python:S123",
        "severity": "MAJOR",
        "component": "fafa33_Project-Hunter:src/x.py",
        "line": 7,
        "message": "problem",
    }
    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=getter(issues=[issue]))
    assert rows[0]["path"] == "src/x.py"
    assert rows[0]["classification"] is None
    assert rows[0]["invariant"] is None
    assert rows[0]["claimed_family_id"] is None


def test_provider_failure_is_nonblocking_unavailability_evidence():
    def broken(_url: str):
        raise TimeoutError("offline")

    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=broken)
    assert rows[0]["availability"] == "unavailable"
    assert rows[0]["classification"] is None


def test_oversized_issue_set_fails_closed_without_partial_learning():
    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=getter(total=101))
    assert rows[0]["availability"] == "unavailable"
    assert "bounded limit" in rows[0]["message"]


def test_analysis_sha_is_revalidated_after_issue_fetch():
    calls = {"meta": 0}

    def get(url: str):
        if "measures/component_tree" in url:
            return {
                "components": [
                    {
                        "key": "fafa33_Project-Hunter:src/x.py",
                        "measures": [{"metric": "new_duplicated_lines", "periods": [{"value": "33"}]}],
                    }
                ]
            }
        if "measures/component" in url:
            return {
                "component": {
                    "measures": [
                        {"metric": "new_duplicated_lines_density", "periods": [{"value": "0"}]},
                        {"metric": "new_duplicated_lines", "periods": [{"value": "0"}]},
                    ]
                }
            }
        if "project_pull_requests" in url:
            calls["meta"] += 1
            sha = HEAD if calls["meta"] == 1 else "c" * 40
            return {"pullRequests": [{"key": "494", "commit": {"sha": sha}}]}
        return {"issues": [], "total": 0}

    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=get)
    assert calls["meta"] == 2
    assert rows[0]["availability"] == "unavailable"
    assert "changed during collection" in rows[0]["message"]


def test_inconsistent_issue_count_fails_closed():
    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=getter(issues=[], total=1))
    assert rows[0]["availability"] == "unavailable"
    assert "count is inconsistent" in rows[0]["message"]


def test_actual_issue_list_cannot_exceed_bound_even_if_total_lies():
    issues = [{"key": str(i)} for i in range(module.MAX_ISSUES + 1)]
    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=getter(issues=issues, total=1))
    assert rows[0]["availability"] == "unavailable"
    assert "bounded limit" in rows[0]["message"]


def test_malformed_sonar_issue_cannot_be_dropped_into_false_clean_result():
    for malformed in (None, {"message": "missing key"}, {"key": 42}):
        rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=getter(issues=[malformed]))
        assert len(rows) == 1
        assert rows[0]["availability"] == "unavailable"
        assert "malformed issue" in rows[0]["message"]


def test_malformed_issue_in_either_response_prevents_partial_findings():
    valid = {"key": "real", "component": "fafa33_Project-Hunter:src/x.py", "message": "real issue"}
    for malformed_resolved in (False, True):

        def get(url: str, *, malformed_resolved: bool = malformed_resolved):
            if "project_pull_requests" in url:
                return {"pullRequests": [{"key": "494", "commit": {"sha": HEAD}}]}
            if ("resolved=true" in url) == malformed_resolved:
                return {"issues": [valid, None], "total": 2}
            return {"issues": [valid], "total": 1}

        rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=get)
        assert len(rows) == 1
        assert rows[0]["availability"] == "unavailable"
        assert "malformed issue" in rows[0]["message"]


def test_resolved_finding_is_still_observed_with_stable_identity():
    issue = {
        "key": "AaGNUnVwvW-F6WQX-cKx",
        "rule": "python:S2083",
        "severity": "CRITICAL",
        "component": "fafa33_Project-Hunter:scripts/hunter_issue_evidence_writer.py",
        "message": "Path Traversal",
        "issueStatus": "FIXED",
    }
    seen = []

    def get(url: str):
        seen.append(url)
        return getter(issues=[issue])(url)

    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=get)
    assert "resolved=false" in seen[1]
    assert "resolved=true" in seen[2]
    assert rows[0]["event_id"] == "sonar-issue-AaGNUnVwvW-F6WQX-cKx"
    assert "sonar_status=FIXED" in rows[0]["message"]
    assert rows[0]["classification"] is None


def test_sonar_observation_enters_existing_signed_ledger_ingestion_contract():
    from hunter.automation import issue_agent_knowledge as knowledge

    issue = {
        "key": "AaGNUnVwvW-F6WQX-cKx",
        "rule": "python:S2083",
        "severity": "CRITICAL",
        "component": "fafa33_Project-Hunter:scripts/hunter_issue_evidence_writer.py",
        "message": "Path Traversal",
        "issueStatus": "FIXED",
    }
    observation = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=getter(issues=[issue]))[0]
    evidence = knowledge.finding_from_observation(observation, repository_id=1292945327, trusted_reviewers=frozenset())
    assert evidence["provenance"]["provider"] == "sonar"
    assert evidence["provenance"]["source_issue_key"] == issue["key"]
    assert (
        evidence["finding_id"]
        == knowledge.finding_from_observation(
            {**observation, "reviewed_head_sha": "c" * 40},
            repository_id=1292945327,
            trusted_reviewers=frozenset(),
        )["finding_id"]
    )


def duplication_getter(*, density="6.9", duplicated="33", missing=False):
    """One reusable Sonar metric fixture; individual tests vary only the evidence."""

    def get(url: str):
        if "measures/component_tree" in url:
            return {
                "components": [
                    {
                        "key": "fafa33_Project-Hunter:src/x.py",
                        "measures": [{"metric": "new_duplicated_lines", "periods": [{"value": duplicated}]}],
                    }
                ]
            }
        if "measures/component" in url:
            measures = (
                []
                if missing
                else [
                    {"metric": "new_duplicated_lines_density", "periods": [{"value": density}]},
                    {"metric": "new_duplicated_lines", "periods": [{"value": duplicated}]},
                ]
            )
            return {"component": {"measures": measures}}
        return getter()(url)

    return get


def test_duplication_quality_gate_failure_is_ingested_without_claiming_authority():
    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=duplication_getter())
    assert len(rows) == 1
    assert rows[0]["event_id"].startswith(f"sonar-issue-duplication-{HEAD}-")
    assert rows[0]["path"] == "src/x.py"
    assert "6.9%" in rows[0]["message"]
    assert rows[0]["classification"] is None
    assert rows[0]["claimed_family_id"] is None


def test_missing_duplication_metrics_cannot_be_reported_as_clean():
    rows = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=duplication_getter(missing=True))
    assert rows[0]["availability"] == "unavailable"
    assert "duplication" in rows[0]["message"]


def test_duplication_observation_is_accepted_by_canonical_finding_contract():
    from hunter.automation import issue_agent_knowledge as knowledge

    observation = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=duplication_getter())[0]
    evidence = knowledge.finding_from_observation(observation, repository_id=1292945327, trusted_reviewers=frozenset())
    assert evidence["provenance"]["provider"] == "sonar"
    assert evidence["provenance"]["path"] == "src/x.py"
    assert evidence["provenance"]["reviewed_head_sha"] == HEAD


def test_sonar_preserves_material_finding_category_and_status_without_adjudication():
    for provider_fields, expected in (
        ({"type": "VULNERABILITY"}, ("security",)),
        ({"type": "BUG"}, ("correctness",)),
        ({"type": "CODE_SMELL"}, ()),
        (
            {"impacts": [{"softwareQuality": "RELIABILITY"}, {"softwareQuality": "SECURITY"}]},
            ("correctness", "security"),
        ),
    ):
        issue = {
            "key": "exact-finding",
            "component": "fafa33_Project-Hunter:src/x.py",
            "message": "provider finding",
            "issueStatus": "FIXED",
            **provider_fields,
        }
        [observation] = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=getter(issues=[issue]))
        assert observation["sonar_material_categories"] == list(expected)
        assert observation["sonar_provider_status"] == "FIXED"
        assert observation["classification"] is None
        assert observation["fix_reference"] is None
        assert observation["reviewed_head_sha"] == HEAD


def test_material_sonar_finding_requires_exact_signed_resolution_in_existing_verdict() -> None:
    from collections.abc import Mapping
    from typing import Any

    from hunter.automation import issue_agent_knowledge as knowledge

    issue = {
        "key": "material-finding",
        "component": "fafa33_Project-Hunter:src/x.py",
        "message": "provider finding",
        "type": "VULNERABILITY",
        "issueStatus": "FIXED",
    }
    [observation] = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=getter(issues=[issue]))
    repository_id = 1292945327
    trusted_reviewers: frozenset[str] = frozenset()
    evidence = knowledge.finding_from_observation(
        observation, repository_id=repository_id, trusted_reviewers=trusted_reviewers
    )
    finding = evidence["finding_id"]

    def verdict(view: knowledge.KnowledgeView, row: Mapping[str, Any] = observation) -> str:
        return knowledge.receipt_verdict(view, [row], repository_id=repository_id, trusted_reviewers=trusted_reviewers)[
            0
        ]

    assert verdict(knowledge.KnowledgeView(repository_id=repository_id)) == "failure"
    item = knowledge.Finding(
        ingested=evidence,
        receipt={
            "correction_commit": HEAD,
            "finding_id": finding,
            "fingerprint": evidence["fingerprint"],
            "regression_evidence": ["tests/test_example.py::test_material"],
        },
        proven={
            "remediated_head_sha": HEAD,
            "regression_tests": ["tests/test_example.py::test_material"],
        },
    )
    view = knowledge.KnowledgeView(repository_id=repository_id, findings={finding: item})
    assert verdict(view) == "success"
    assert verdict(view, {**observation, "reviewed_head_sha": "c" * 40}) == "failure"
    assert verdict(view, {**observation, "sonar_provider_status": "OPEN"}) == "failure"
    assert verdict(view, {**observation, "sonar_material_categories": []}) == "success"
    item.receipt_v2_transport_only = True
    assert verdict(view) == "failure"


def test_disputed_sonar_status_cannot_erase_an_observed_material_finding():
    from hunter.automation import issue_agent_knowledge as knowledge

    key = "same-issue"
    metadata = {"key": key, "component": "fafa33_Project-Hunter:src/a.py", "rule": "python:S8544"}
    calls = []

    def get(url):
        calls.append(url)
        if "resolved=false" in url:
            return {"total": 1, "issues": [{**metadata, "type": "VULNERABILITY", "issueStatus": "OPEN"}]}
        if "resolved=true" in url:
            return {"total": 1, "issues": [{**metadata, "type": "CODE_SMELL", "issueStatus": "FIXED"}]}
        return getter()(url)

    [observation] = module.collect("fafa33_Project-Hunter", 494, HEAD, BASE, get_json=get)
    assert observation["event_id"] == "sonar-issue-" + key
    assert observation["sonar_material_categories"] == ["security"]
    assert observation["sonar_provider_status"] == "UNKNOWN"
    assert observation["classification"] is None
    assert len(calls) == 5

    state, _ = knowledge.receipt_verdict(
        knowledge.KnowledgeView(repository_id=1292945327),
        [observation],
        repository_id=1292945327,
        trusted_reviewers=frozenset(),
    )
    assert state == "failure"
