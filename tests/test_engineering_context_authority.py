from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from preventive_test_support import _family
from test_issue_agent_roles import (
    AUTH,
    ISSUE,
    RESULT_KEY,
    RecordingIsolation,
    _artifact,
    authorize,
    execute,
    executor_config,
    roles,
    state,
    validate,
)
from test_issue_agent_roles import (
    repos as repos,
)

from hunter.automation.n8n_handoff import serialize_prompt_automation_handoff
from hunter.evidence_intelligence.engineering_context_authority import (
    EngineeringContextAuthority,
    EngineeringContextAuthorityError,
)
from hunter.evidence_intelligence.smart_prompt_routing import (
    ENGINEERING_IMPLEMENT_TASK_KEY,
    PromptTaskCompilationResult,
    PromptTaskUnreadyError,
    SmartPromptMachine,
    VerifiedRuntimeCapacity,
    runtime_engineering_profile,
)
from hunter.task_scope import TaskScopeContract


def _scope(*paths: str) -> TaskScopeContract:
    return TaskScopeContract(task_id="test-task", branch_pattern="issue-*", base_sha="a" * 40, allowed_paths=paths)


def _registry(tmp_path: Path, families: list[dict[str, object]]) -> Path:
    path = tmp_path / "DEFECT_REGISTRY.json"
    path.write_text(json.dumps({"version": 1, "families": families}), encoding="utf-8")
    return path


#: A long, repeated invariant paragraph, standing in for a real family's
#: verbose prose so bounded-selection tests can force overflow without
#: constructing hundreds of families.
_LONG_INVARIANT = (
    "This is a deliberately long, repeated canonical invariant paragraph used only to "
    "simulate realistic registry prose size in a test, standing in for the kind of "
    "multi-sentence rationale a real defect family's invariant field actually carries. "
) * 4


def test_implementation_context_selects_applicable_families_deterministically(tmp_path: Path) -> None:
    path = _registry(tmp_path, [_family("DFF-002", "scripts/"), _family("DFF-001", "src/hunter/")])
    authority = EngineeringContextAuthority(registry_path=path)

    first = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/", "scripts/"))
    second = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/", "scripts/"))

    assert first == second
    assert [item["id"] for item in first["applicable_defect_families"]] == ["DFF-001", "DFF-002"]


def test_duplicate_family_identity_fails_closed(tmp_path: Path) -> None:
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [_family("DFF-001"), _family("DFF-001")]))
    with pytest.raises(EngineeringContextAuthorityError, match="duplicate defect family"):
        authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/", "scripts/"))


def test_malformed_applicability_fails_closed(tmp_path: Path) -> None:
    family = _family("DFF-001")
    family["applicability"] = {"changed_paths": "src/hunter/"}
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [family]))
    with pytest.raises(EngineeringContextAuthorityError, match="changed_paths"):
        authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/", "scripts/"))


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("lifecycle", "invented", "lifecycle must be canonical"),
        ("prevention_boundary", "deploy-now", "prevention boundary must be canonical"),
    ],
)
def test_noncanonical_registry_domains_fail_closed(tmp_path: Path, field: str, value: str, match: str) -> None:
    family = _family("DFF-001")
    if field == "lifecycle":
        family["lifecycle"] = value
    else:
        prevention = cast(dict[str, object], family["prevention"])
        prevention["boundary"] = value
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [family]))

    with pytest.raises(EngineeringContextAuthorityError, match=match):
        authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/", "scripts/"))


def test_caller_text_is_not_an_input_to_family_selection(tmp_path: Path) -> None:
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [_family("DFF-018")]))
    context = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/", "scripts/"))
    families = cast(list[dict[str, object]], context["applicable_defect_families"])
    assert families[0]["id"] == "DFF-018"
    assert "task_text" not in json.dumps(context, sort_keys=True)


def test_multi_surface_family_survives_when_one_surface_is_still_permitted(tmp_path: Path) -> None:
    family = _family("DFF-MULTI", "src/hunter/automation/")
    family["applicability"] = {"changed_paths": ["src/hunter/automation/", "scripts/"], "rationale": "test"}
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [family]))
    scope = TaskScopeContract(
        task_id="test-task",
        branch_pattern="issue-*",
        base_sha="a" * 40,
        allowed_paths=("src/hunter/automation/",),
        prohibited_paths=("scripts/",),
    )
    result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope)
    assert [item["id"] for item in result["applicable_defect_families"]] == ["DFF-MULTI"]


def test_compiled_context_carries_the_no_repository_rediscovery_execution_rule(tmp_path: Path) -> None:
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [_family("DFF-018")]))
    context = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/", "scripts/"))

    discipline = cast(list[str], context["execution_discipline"])
    assert discipline, "execution_discipline must be non-empty for every compiled engineering context"
    joined = " ".join(discipline).lower()
    assert "restart" in joined and "onboarding" in joined
    assert "full test suite" in joined
    assert "concrete evidence" in joined


def test_compiled_context_forbids_self_declared_completion(tmp_path: Path) -> None:
    """Prevention-of-premature-completion invariant: reachable from a fresh agent
    session before it ever gets to declare anything "done"."""

    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [_family("DFF-018")]))
    context = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/", "scripts/"))

    joined = " ".join(cast(list[str], context["execution_discipline"])).lower()
    assert "does not itself complete a mission" in joined
    assert "immutable to the agent" in joined
    assert "evaluate_completion_claim" in joined


def test_execution_discipline_requires_red_to_normal_transition_and_execution_budget(tmp_path: Path) -> None:
    """Issue #794 / DFF-092: the machine-readable SPM/DPM execution contract must
    carry the execution-budget and RED-to-normal transition rules, reachable from a
    fresh agent session through the existing compile path before any expensive run."""

    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [_family("DFF-018")]))
    context = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/", "scripts/"))

    joined = " ".join(cast(list[str], context["execution_discipline"])).lower()
    # Verify candidate phase / exact HEAD / toolchain / selectors before expensive runs.
    assert "candidate phase" in joined and "exact head" in joined and "toolchain" in joined
    # A tests-first-red candidate is never completion evidence; transition with the governed mechanism.
    assert "tests-first-red" in joined and "never completion evidence" in joined
    assert ".hunter-preflight-mode" in joined
    # Full local suite requires a mandatory contract; never retry unchanged failure or restart a running suite.
    assert "full local suite" in joined and "mandatory contract" in joined
    assert "restart an already-running suite" in joined
    # Owner #532 comment 8238412011: the existing shared contract prevents complexity before it is introduced.
    for required in (
        "minimum necessary complexity",
        "before design or implementation, prove necessity",
        "component, dependency, contract, test, gate and operation",
        "canonical decision authority per capability",
        "independent verification",
        "artificial dependencies, redundant coverage and retired mechanisms at their source",
        "actual change impact at the owning stage",
        "cross-stage proof needs independent justification",
        "reuse valid signed evidence",
        "grow knowledge without unnecessary complexity or cost",
        "security, coverage, provenance, fail-closed behavior and independent recovery",
        "exceptions require demonstrated necessity and explicit owner approval",
    ):
        assert required in joined


def test_execution_discipline_requires_independent_governance_recovery(tmp_path: Path) -> None:
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [_family("DFF-018", "scripts/")]))
    context = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/"))
    rules = " ".join(cast(list[str], context["execution_discipline"]))
    assert "independent recovery with the component under repair unavailable" in rules
    assert "does not authorize live action or candidate self-approval" in rules
    assert "without blocking unrelated authorized offline product work" in rules


def test_governance_recovery_family_is_selected_from_canonical_registry() -> None:
    context = EngineeringContextAuthority().compile(
        ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("docs/CODE_WRITE_POLICY.json")
    )
    families = cast(list[dict[str, object]], context["applicable_defect_families"])
    # The canonical family ID and mandatory invariant are the contract.
    # A compact metadata representation may omit its display title, but
    # must never omit the applicable rule or shorten its invariant.
    registry = json.loads((Path(__file__).resolve().parents[1] / "docs/DEFECT_REGISTRY.json").read_text())
    canonical = next(family for family in registry["families"] if family["id"] == "DFF-130")
    assert canonical["title"] == "governance-recovery-circular-authority"
    selected = [family for family in families if family.get("id") == "DFF-130"]
    assert len(selected) == 1
    assert selected[0]["invariant"] == canonical["invariant"]
    assert selected[0].get("title", canonical["title"]) == canonical["title"]
    assert "DFF-130" not in context["elided_family_ids"]


def test_execution_discipline_is_fixed_and_does_not_vary_with_scope_or_families(tmp_path: Path) -> None:
    path = _registry(tmp_path, [_family("DFF-001", "src/hunter/"), _family("DFF-002", "scripts/")])
    authority = EngineeringContextAuthority(registry_path=path)

    narrow = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/"))
    broad = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/", "scripts/"))

    assert narrow["execution_discipline"] == broad["execution_discipline"]


def test_directory_matched_family_keeps_full_detail_when_budget_easily_allows_it(tmp_path: Path) -> None:
    """A directory-root match is not downgraded merely for matching through a
    directory; it keeps full detail whenever the budget has room, exactly
    like a file-specific match does (Codex P1 finding on PR #536)."""

    family = _family("DFF-DIR", "scripts/")
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [family]))

    result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/"))

    families = cast(list[dict[str, object]], result["applicable_defect_families"])
    assert families == [
        {
            "id": "DFF-DIR",
            "title": "title-DFF-DIR",
            "invariant": "invariant-DFF-DIR",
            "lifecycle": "regression-tested",
            "prevention_boundary": "review",
        }
    ]


def test_dotfile_directory_root_is_classified_as_a_directory_not_a_file(tmp_path: Path) -> None:
    """A registry root like ``.github/`` must not be treated as more specific

    than it is merely because its leaf name starts with a dot (Codex P2
    finding on PR #536): it is a directory match, downgraded before a
    genuinely file-specific match under a constrained budget."""

    dotfile_dir = _family("DFF-DOTDIR", ".github/", invariant=_LONG_INVARIANT)
    exact_file = _family("DFF-EXACT-FILE", "scripts/hunter_x", invariant=_LONG_INVARIANT)
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [dotfile_dir, exact_file]))
    scope = _scope(".github/", "scripts/hunter_x")

    result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope, budget_bytes=1_200)

    families = cast(list[dict[str, object]], result["applicable_defect_families"])
    by_id = {item["id"]: item for item in families}
    assert "invariant" not in by_id["DFF-DOTDIR"], ".github/ must be treated as a directory root, downgraded first"
    assert "invariant" in by_id["DFF-EXACT-FILE"], "an extensionless exact file match must keep full detail"


def test_broad_family_survives_nested_prohibition_when_permitted_surface_remains(tmp_path: Path) -> None:
    family = _family("DFF-BROAD", "src/hunter/")
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [family]))
    scope = TaskScopeContract(
        task_id="test-task",
        branch_pattern="issue-*",
        base_sha="a" * 40,
        allowed_paths=("src/hunter/",),
        prohibited_paths=("src/hunter/automation/",),
    )
    result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope)
    assert [item["id"] for item in result["applicable_defect_families"]] == ["DFF-BROAD"]


# --- PR #535 live evidence: bounded, relevance-driven prevention context
# --- compilation. Canonical knowledge (docs/DEFECT_REGISTRY.json) may grow
# --- without bound; the compiled per-task prompt must not grow linearly
# --- with it. Ported alongside the mechanism from PR #535's own SPM/DPM fix,
# --- since this branch's own registry additions are subject to the exact
# --- same recurring defect class (registry growth -> prompt budget overflow).


def test_unrelated_registry_growth_does_not_grow_a_narrow_tasks_prompt(tmp_path: Path) -> None:
    """TEST 1 -- registry growth != linear prompt growth for a narrow scope."""

    relevant = _family("DFF-001", "scripts/hunter_narrow_task.py", invariant=_LONG_INVARIANT)
    unrelated = [_family(f"DFF-U{i:03d}", f"unrelated/module_{i}.py", invariant=_LONG_INVARIANT) for i in range(60)]
    scope = _scope("scripts/hunter_narrow_task.py")
    baseline = EngineeringContextAuthority(registry_path=_registry(tmp_path, [relevant])).compile(
        ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope
    )
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [relevant, *unrelated]))
    result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope)

    families = cast(list[dict[str, object]], result["applicable_defect_families"])
    assert [item["id"] for item in families] == ["DFF-001"]
    assert "elided_family_ids" not in result
    blob = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    # Registry growth may change only the inventory count, not the actual
    # context or the immutable global execution discipline. Physical capacity
    # is verified by the adaptive compiler, not a legacy fixture byte ceiling.
    assert result["applicable_defect_families"] == baseline["applicable_defect_families"]
    assert result["selected_prevention_rules_sha256"] == baseline["selected_prevention_rules_sha256"]
    assert result["execution_discipline"] == baseline["execution_discipline"]
    before_coverage = dict(cast(dict[str, object], baseline["dependency_coverage"]))
    after_coverage = dict(cast(dict[str, object], result["dependency_coverage"]))
    assert before_coverage.pop("registered_families") == 1
    assert after_coverage.pop("registered_families") == 61
    assert before_coverage == after_coverage
    baseline_blob = json.dumps(baseline, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert len(blob.encode("utf-8")) - len(baseline_blob.encode("utf-8")) == len(str(61)) - len(str(1))
    assert all(f"DFF-U{i:03d}" not in blob for i in range(60))


def test_broad_allowed_root_does_not_authorise_inlining_every_touching_family(tmp_path: Path) -> None:
    """TEST 2 -- a broad allowed_paths root is not blanket authority to inline

    every family that merely touches it in full, once the budget is
    constrained: the compiled prompt must still fit."""

    broad_families = [
        _family(f"DFF-B{i:03d}", "scripts/", invariant=_LONG_INVARIANT, lifecycle="recorded") for i in range(30)
    ]
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, broad_families))
    scope = _scope("src/", "scripts/", "tests/", "docs/")

    result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope, budget_bytes=3_000)

    families = cast(list[dict[str, object]], result["applicable_defect_families"])
    assert len(families) == 30, "every broad-matching family is still applicable, none silently dropped from count"
    full_detail = [item for item in families if "invariant" in item]
    assert len(full_detail) < 30, "not every broadly-matched family may be inlined in full under a real budget"
    blob = json.dumps(families, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert len(blob.encode("utf-8")) <= 3_000


def test_a_specific_relevant_defect_survives_bounded_selection_in_full(tmp_path: Path) -> None:
    """TEST 3 -- compaction must never be achieved by dropping the genuinely

    relevant (exact-file-matched) prevention requirement."""

    broad_families = [
        _family(f"DFF-B{i:03d}", "scripts/", invariant=_LONG_INVARIANT, lifecycle="recorded") for i in range(30)
    ]
    relevant = _family("DFF-RELEVANT", "scripts/hunter_review_orchestrator.py", invariant=_LONG_INVARIANT)
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [relevant, *broad_families]))
    scope = _scope("src/", "scripts/", "tests/", "docs/")

    result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope, budget_bytes=3_000)

    families = cast(list[dict[str, object]], result["applicable_defect_families"])
    by_id = {item["id"]: item for item in families}
    assert "DFF-RELEVANT" in by_id
    assert "invariant" in by_id["DFF-RELEVANT"], "the exact-file match must keep its full detail"


def test_equivalent_prevention_invariants_are_deduplicated_not_deleted(tmp_path: Path) -> None:
    """TEST 4 -- families explicitly declared equivalent render once."""

    first = _family("DFF-DUP-A", "scripts/hunter_x.py", invariant=_LONG_INVARIANT, equivalence_class="same-thing")
    second = _family("DFF-DUP-B", "scripts/hunter_x.py", invariant=_LONG_INVARIANT, equivalence_class="same-thing")
    registry_path = _registry(tmp_path, [first, second])
    registry_before = json.loads(registry_path.read_text(encoding="utf-8"))
    authority = EngineeringContextAuthority(registry_path=registry_path)

    result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/hunter_x.py"))

    families = cast(list[dict[str, object]], result["applicable_defect_families"])
    assert len(families) == 1
    assert families[0]["id"] in {"DFF-DUP-A", "DFF-DUP-B"}
    # Canonical registry itself is untouched: both entries remain on disk.
    assert len(registry_before["families"]) == 2
    assert {f["id"] for f in registry_before["families"]} == {"DFF-DUP-A", "DFF-DUP-B"}


def test_dedup_picks_the_more_specific_representative_deterministically(tmp_path: Path) -> None:
    coarse = _family("DFF-COARSE", "scripts/", invariant=_LONG_INVARIANT, equivalence_class="shared")
    precise = _family(
        "DFF-PRECISE", "scripts/hunter_review_orchestrator.py", invariant=_LONG_INVARIANT, equivalence_class="shared"
    )
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [coarse, precise]))

    result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/"))

    families = cast(list[dict[str, object]], result["applicable_defect_families"])
    assert [item["id"] for item in families] == ["DFF-PRECISE"]


def test_bounded_selection_fails_closed_rather_than_truncating_when_nothing_fits(tmp_path: Path) -> None:
    """TEST 5 -- a hard bound that genuinely cannot be met fails closed."""

    exact_files = [
        _family(f"DFF-F{i:03d}", f"scripts/hunter_file_{i}.py", invariant=_LONG_INVARIANT) for i in range(10)
    ]
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, exact_files))
    scope = _scope(*(f"scripts/hunter_file_{i}.py" for i in range(10)))

    with pytest.raises(EngineeringContextAuthorityError, match="exceeds its .*-byte budget by"):
        authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope, budget_bytes=200)


def test_selection_is_deterministic_and_offline_across_repeated_compiles(tmp_path: Path) -> None:
    families = [
        _family(f"DFF-B{i:03d}", "scripts/", invariant=_LONG_INVARIANT, lifecycle="recorded") for i in range(20)
    ]
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, families))
    scope = _scope("src/", "scripts/", "tests/", "docs/")

    first = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope, budget_bytes=2_500)
    second = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope, budget_bytes=2_500)

    assert first == second


def test_representative_engineering_implement_scope_fits_the_real_prevention_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TEST 6 -- the real, current docs/DEFECT_REGISTRY.json must compile, for

    the exact scope every Issue Agent test shares
    (``tests/issue_agent_wire.py::issue_body_with_scope``), within the real
    unchanged prevention-context budget. This is a live regression pin against
    this branch's actual registry content, not a fixed family-id list, since
    which families are present is registry content, not mechanism behavior.
    """

    from hunter.evidence_intelligence.smart_prompt_routing import ENGINEERING_IMPLEMENT_PROFILE

    authority = EngineeringContextAuthority()
    scope = TaskScopeContract(
        task_id="test-task",
        branch_pattern="issue-*",
        base_ref="main",
        base_sha="a" * 40,
        allowed_paths=("src/", "scripts/", "tests/", "docs/"),
        prohibited_paths=(),
    )

    machine = _capacity_machine(monkeypatch, tmp_path, authority)
    result, context = _capacity_prompt(machine, scope, "Preserve every mandatory engineering invariant.")
    families = cast(list[dict[str, object]], context["applicable_defect_families"])
    assert families, "the representative scope must select at least one applicable family"
    artifact = result.compilation.orchestration.build_result.prompt_artifact
    assert artifact is not None
    assert artifact.measured_size_bytes <= ENGINEERING_IMPLEMENT_PROFILE.capability.available_input_bytes
    registry = json.loads((Path(__file__).resolve().parents[1] / "docs/DEFECT_REGISTRY.json").read_text())
    mandatory = EngineeringContextAuthority._mandatory_family_ids(registry, scope.allowed_paths)
    canonical = {f["id"]: f for f in registry["families"]}
    rendered = {f["id"]: f for f in families}
    assert all(
        rendered[i]["invariant"] == canonical[i]["invariant"]
        and rendered[i]["prevention_boundary"] == canonical[i]["prevention"]["boundary"]
        for i in mandatory
    )
    assert not mandatory.intersection(context.get("elided_family_ids", []))


def test_hosted_noneditable_install_uses_explicit_checkout_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hosted pip installs cannot locate checkout docs relative to site-packages."""
    checkout = tmp_path / "checkout"
    registry = checkout / "docs" / "DEFECT_REGISTRY.json"
    registry.parent.mkdir(parents=True)
    registry.write_text('{"families": []}', encoding="utf-8")
    monkeypatch.chdir(checkout)
    authority = EngineeringContextAuthority(registry_path=Path.cwd() / "docs" / "DEFECT_REGISTRY.json")
    assert authority._families() == []
    registry.unlink()
    with pytest.raises(EngineeringContextAuthorityError, match="defect registry is unavailable"):
        authority._families()


def test_issue_496_elided_rule_changes_auditable_prevention_identity(tmp_path: Path) -> None:
    """An elided rule must still change the compiled context's identity."""
    families = [_family(f"DFF-B{i:03d}", "scripts/", invariant=_LONG_INVARIANT) for i in range(30)]
    path = _registry(tmp_path, families)
    authority = EngineeringContextAuthority(registry_path=path)
    first = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/"), budget_bytes=1_000)
    assert first["elided_family_ids"]
    digest = first["selected_prevention_rules_sha256"]
    assert isinstance(digest, str) and len(digest) == 64
    # Change an applicable family that was not rendered into the prompt.
    elided_ids = cast(list[str], first["elided_family_ids"])
    elided = elided_ids[0]
    for family in families:
        if family["id"] == elided:
            family["invariant"] = "NEW mandatory canonical rule content"
    _registry(tmp_path, families)
    second = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/"), budget_bytes=1_000)
    assert second["selected_prevention_rules_sha256"] != digest
    assert (
        second["selected_prevention_rules_sha256"]
        == authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/"), budget_bytes=1_000)[
            "selected_prevention_rules_sha256"
        ]
    )


def test_canonical_non_rendered_rule_changes_invalidate_prevention_digest(tmp_path: Path) -> None:
    family = _family("DFF-900")
    path = _registry(tmp_path, [family])
    authority = EngineeringContextAuthority(registry_path=path)
    before = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/"))
    for field, replacement in (
        ("regression_evidence", ["tests/test_other.py::test_other"]),
        ("sources", ["another-source"]),
        ("applicability", {"changed_paths": ["src/hunter/"], "rationale": "updated"}),
        ("prevention", {"mechanism": "new mechanism", "boundary": "review"}),
    ):
        changed = dict(family)
        changed[field] = replacement
        _registry(tmp_path, [changed])
        after = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/"))
        assert after["selected_prevention_rules_sha256"] != before["selected_prevention_rules_sha256"], field


def test_identical_signed_finding_overlays_share_one_instruction_but_keep_all_identities(tmp_path: Path) -> None:
    registry = _registry(tmp_path, [_family("DFF-001", "scripts/")])
    repeated = {
        "title": "open-reviewer-finding-pr-12",
        "invariant": "Unresolved reviewer finding on scripts/tool.py: unsafe shell quoting",
        "lifecycle": "recorded",
        "applicability": {"changed_paths": ["scripts/tool.py"]},
        "prevention": {"boundary": "review"},
    }
    overlay = [{"id": f"KF-{i:012d}", **repeated} for i in range(40)]
    authority = EngineeringContextAuthority(registry_path=registry, knowledge_overlay=overlay)
    first = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/"), budget_bytes=3_000)
    assert first == authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/"), budget_bytes=3_000)
    aliases = cast(dict[str, list[str]], first["identical_finding_aliases"])
    assert len(aliases) == 1
    assert len(next(iter(aliases.values()))) == 39
    rendered = cast(list[dict[str, object]], first["applicable_defect_families"])
    assert sum(str(entry["id"]).startswith("KF-") for entry in rendered) == 40
    assert sum("same_prevention_as" in entry for entry in rendered) == 39
    assert all(entry["same_prevention_as"] == "KF-000000000000" for entry in rendered if "same_prevention_as" in entry)
    changed = [
        {**entry, "invariant": "a different rule"} if entry["id"] == "KF-000000000039" else entry for entry in overlay
    ]
    second = EngineeringContextAuthority(registry_path=registry, knowledge_overlay=changed).compile(
        ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/"), budget_bytes=3_000
    )
    assert second["selected_prevention_rules_sha256"] != first["selected_prevention_rules_sha256"]


def test_issue_496_final_compaction_keeps_exact_file_id_and_boundary(tmp_path: Path) -> None:
    """A dense exact-file scope must fit without dropping identities or changing the budget."""
    families = [_family(f"DFF-X{i:03d}", f"scripts/target_{i}.py", invariant=_LONG_INVARIANT) for i in range(80)]
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, families))
    scope = _scope(*[f"scripts/target_{i}.py" for i in range(80)])
    first = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope, budget_bytes=4_500)
    second = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope, budget_bytes=4_500)
    assert first == second
    rendered = cast(list[dict[str, object]], first["applicable_defect_families"])
    assert {str(item["id"]) for item in rendered} == {f"DFF-X{i:03d}" for i in range(80)}
    assert all(item["prevention_boundary"] == "review" for item in rendered)
    assert "elided_family_ids" not in first
    assert any("title" not in item for item in rendered)
    assert len(json.dumps(rendered, sort_keys=True, separators=(",", ":")).encode()) <= 4_500


def test_trusted_publisher_learning_is_selected_for_exact_workflow() -> None:
    context = EngineeringContextAuthority().compile(
        ENGINEERING_IMPLEMENT_TASK_KEY,
        scope=_scope(".github/workflows/hunter-trusted-preflight-upgrade.yml"),
    )
    families = context["applicable_defect_families"]
    assert isinstance(families, list)
    assert any(family["id"] == "DFF-014" for family in families)


def test_onchain_execution_budget_family_reaches_spm_context() -> None:
    context = EngineeringContextAuthority().compile(
        ENGINEERING_IMPLEMENT_TASK_KEY,
        scope=_scope("src/hunter/onchain/", "configs/onchain.yaml"),
        budget_bytes=1_000_000,
    )
    families = cast(list[dict[str, object]], context["applicable_defect_families"])
    family = next((item for item in families if item.get("id") == "DFF-103"), None)
    assert family is not None
    invariant = str(family.get("invariant", ""))
    for token in ("REQUEST_LIMIT", "TIMEOUT_SECONDS", "retry_limit", "DEADLINE_SECONDS", "max_block_range"):
        assert token in invariant


def test_onchain_range_and_provenance_families_reach_spm_context() -> None:
    context = EngineeringContextAuthority().compile(
        ENGINEERING_IMPLEMENT_TASK_KEY,
        scope=_scope(
            "src/hunter/onchain/",
            "configs/onchain.yaml",
            "tests/test_onchain_capital_flow_acquisition.py",
        ),
        budget_bytes=1_000_000,
    )
    families = cast(list[dict[str, object]], context["applicable_defect_families"])
    range_family = next((item for item in families if item.get("id") == "DFF-104"), None)
    provenance_family = next((item for item in families if item.get("id") == "DFF-105"), None)

    assert range_family is not None
    assert provenance_family is not None
    assert "inclusive" in str(range_family.get("invariant", ""))
    assert "acquisition_timestamp" in str(provenance_family.get("invariant", ""))
    assert "receipt_verified_at" in str(provenance_family.get("invariant", ""))


def test_issue_587_review_remediation_families_reach_spm_context() -> None:
    context = EngineeringContextAuthority().compile(
        ENGINEERING_IMPLEMENT_TASK_KEY,
        scope=_scope(
            "src/hunter/onchain/",
            "src/hunter/discovery/",
            "tests/test_onchain_capital_flow_acquisition.py",
            "tests/test_global_discovery_candidate_registry.py",
        ),
        budget_bytes=1_000_000,
    )
    families = cast(list[dict[str, object]], context["applicable_defect_families"])
    by_id = {str(item.get("id")): item for item in families}

    for family_id in ("DFF-062", "DFF-108", "DFF-064", "DFF-065", "DFF-066", "DFF-067"):
        assert family_id in by_id
    assert "signature" in str(by_id["DFF-062"].get("invariant", "")).lower()
    assert "finalized" in str(by_id["DFF-108"].get("invariant", "")).lower()
    assert "cursor" in str(by_id["DFF-064"].get("invariant", "")).lower()
    assert "catalogue" in str(by_id["DFF-065"].get("invariant", "")).lower()
    assert "replay" in str(by_id["DFF-066"].get("invariant", "")).lower()
    assert "precision" in str(by_id["DFF-067"].get("invariant", "")).lower()


def test_issue_587_identity_and_usd_evidence_families_reach_spm_context() -> None:
    context = EngineeringContextAuthority().compile(
        ENGINEERING_IMPLEMENT_TASK_KEY,
        scope=_scope(
            "configs/onchain.yaml",
            "src/hunter/cli.py",
            "src/hunter/discovery/",
            "src/hunter/historical_acquisition/",
            "src/hunter/market_validation/",
            "src/hunter/onchain/",
            "tests/test_discovery_identity_handoff.py",
            "tests/test_historical_acquisition.py",
            "tests/test_market_validation_input_authority.py",
        ),
        budget_bytes=1_000_000,
    )
    families = cast(list[dict[str, object]], context["applicable_defect_families"])
    by_id = {str(item.get("id")): item for item in families}

    for family_id in ("DFF-068", "DFF-069"):
        assert family_id in by_id
    assert "fail closed" in str(by_id["DFF-068"].get("invariant", "")).lower()
    assert "causal" in str(by_id["DFF-069"].get("invariant", "")).lower()
    assert "canonical valuation" in str(by_id["DFF-069"].get("invariant", "")).lower()
    assert "wallet performance" in str(by_id["DFF-069"].get("invariant", "")).lower()


def test_issue_587_swap_wallet_evidence_families_reach_spm_context() -> None:
    context = EngineeringContextAuthority().compile(
        ENGINEERING_IMPLEMENT_TASK_KEY,
        scope=_scope(
            "configs/onchain.yaml",
            "src/hunter/market_validation/acquisition_sources.py",
            "src/hunter/onchain/adapters.py",
            "src/hunter/onchain/configuration.py",
            "src/hunter/onchain/dex.py",
            "src/hunter/onchain/engine.py",
            "src/hunter/onchain/evidence.py",
            "src/hunter/onchain/models.py",
            "src/hunter/onchain/wallet_performance.py",
            "tests/test_onchain_swap_wallet_evidence.py",
        ),
        budget_bytes=1_000_000,
    )
    families = cast(list[dict[str, object]], context["applicable_defect_families"])
    by_id = {str(item.get("id")): item for item in families}

    for family_id in ("DFF-070", "DFF-071"):
        assert family_id in by_id
    assert "verified pool" in str(by_id["DFF-070"].get("invariant", "")).lower()
    assert "rpc budget" in str(by_id["DFF-070"].get("invariant", "")).lower()
    assert "fifo" in str(by_id["DFF-071"].get("invariant", "")).lower()
    assert "fees" in str(by_id["DFF-071"].get("invariant", "")).lower()


def test_issue_587_current_head_codex_review_families_reach_spm_context() -> None:
    context = EngineeringContextAuthority().compile(
        ENGINEERING_IMPLEMENT_TASK_KEY,
        scope=_scope(
            "src/hunter/discovery/capacity.py",
            "src/hunter/discovery/engine.py",
            "src/hunter/discovery/identity.py",
            "src/hunter/discovery/models.py",
            "src/hunter/discovery/providers.py",
            "src/hunter/discovery/repository.py",
            "src/hunter/market_validation/acquisition_sources.py",
            "src/hunter/onchain/adapters.py",
            "src/hunter/onchain/engine.py",
            "src/hunter/onchain/wallet_performance.py",
            "tests/test_discovery_identity_handoff.py",
            "tests/test_engineering_context_authority.py",
            "tests/test_global_discovery_candidate_registry.py",
            "tests/test_onchain_swap_wallet_evidence.py",
        ),
        budget_bytes=1_000_000,
    )
    families = cast(list[dict[str, object]], context["applicable_defect_families"])
    by_id = {str(item.get("id")): item for item in families}
    expected = (
        "DFF-072",
        "DFF-073",
        "DFF-074",
        "DFF-075",
        "DFF-076",
        "DFF-077",
        "DFF-078",
        "DFF-079",
        "DFF-094",
        "DFF-095",
        "DFF-096",
        "DFF-097",
        "DFF-099",
    )

    for family_id in expected:
        assert family_id in by_id
    assert "own block" in str(by_id["DFF-072"].get("invariant", "")).lower()
    assert "rpc attempt" in str(by_id["DFF-073"].get("invariant", "")).lower()
    assert "bounded acquisition path" in str(by_id["DFF-073"].get("invariant", "")).lower()
    assert "progress past exact previously signed completed logs" in str(by_id["DFF-073"].get("invariant", "")).lower()
    assert "target asset" in str(by_id["DFF-074"].get("invariant", "")).lower()
    assert "refresh" in str(by_id["DFF-075"].get("invariant", "")).lower()
    assert "complete receipt" in str(by_id["DFF-076"].get("invariant", "")).lower()
    assert "agree across the primary receipt" in str(by_id["DFF-076"].get("invariant", "")).lower()
    assert "contradictory senders fail closed" in str(by_id["DFF-076"].get("invariant", "")).lower()
    assert "normalized" in str(by_id["DFF-077"].get("invariant", "")).lower()
    assert "signed metadata" in str(by_id["DFF-078"].get("invariant", "")).lower()
    assert "completed page" in str(by_id["DFF-079"].get("invariant", "")).lower()
    assert "retry attempt" in str(by_id["DFF-094"].get("invariant", "")).lower()
    assert "canonical chain" in str(by_id["DFF-095"].get("invariant", "")).lower()
    assert "consideration" in str(by_id["DFF-096"].get("invariant", "")).lower()
    assert "provider-wide quota" in str(by_id["DFF-097"].get("invariant", "")).lower()
    assert "market evidence provenance" in str(by_id["DFF-075"].get("invariant", "")).lower()
    assert "last-known provenance" in str(by_id["DFF-075"].get("invariant", "")).lower()
    assert "explicitly unavailable" in str(by_id["DFF-075"].get("invariant", "")).lower()
    assert "excluded from identity evidence" in str(by_id["DFF-075"].get("invariant", "")).lower()
    assert "legacy fingerprints" in str(by_id["DFF-075"].get("invariant", "")).lower()
    assert "malformed json" in str(by_id["DFF-064"].get("invariant", "")).lower()
    assert "unexpected batch payload" in str(by_id["DFF-064"].get("invariant", "")).lower()
    assert "every retry attempt" in str(by_id["DFF-073"].get("invariant", "")).lower()


def test_actions_budget_reaches_writer(tmp_path: Path) -> None:
    authority = EngineeringContextAuthority(
        registry_path=_registry(tmp_path, [_family("DFF-132", ".github/workflows/")])
    )
    context = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope(".github/workflows/"))
    rules = " ".join(cast(list[str], context["execution_discipline"]))
    assert "21000 UTF-16 units" in rules and "expressions via env" in rules


def test_532_trusted_preflight_families_render_full() -> None:
    scope = _scope(
        ".github/workflows/hunter-trusted-preflight-upgrade.yml",
        "docs/DEFECT_REGISTRY.json",
        "scripts/hunter_defect_prevention_preflight.py",
        "scripts/hunter_governance_review_v2.py",
        "scripts/hunter_preflight_reuse_decision.py",
        "scripts/hunter_validation_receipt.py",
        "tests/test_engineering_context_authority.py",
        "tests/test_preflight_reuse_decision.py",
        "tests/test_pr376_prevention_regressions.py",
        "tests/test_hunter_defect_prevention_preflight.py",
        "tests/test_validation_proof_reuse.py",
        "tests/test_hma1_trusted_gate.py",
        "tests/test_connector_write_ingress.py",
        "scripts/hunter_validation_reuse.py",
        "tests/test_hunter_ci_impact.py",
        "tests/test_hunter_governance_review_v2.py",
        "tests/test_issue_419_trusted_parallel_lane.py",
        "tests/test_recent_preflight_defect_registry.py",
    )
    registry = json.loads((Path(__file__).resolve().parents[1] / "docs/DEFECT_REGISTRY.json").read_text())
    obligation = next(item for item in registry["preventive_obligations"] if item["id"] == "PO-532-TRUSTED-PREFLIGHT")
    expected = set(obligation["families"])
    context = EngineeringContextAuthority().compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope)
    rendered = {item["id"]: item for item in context["applicable_defect_families"]}
    assert expected.isdisjoint(context.get("elided_family_ids", []))
    assert expected <= rendered.keys()
    assert all(rendered[identifier].get("invariant") for identifier in expected)
    # Independently derive every directly applicable authored obligation, not
    # just the nine PO-532 members. Mandatory means exact canonical text.
    from hunter.task_scope import path_matches_scope_entry

    mandatory = {
        identifier
        for item in registry["preventive_obligations"]
        if any(path_matches_scope_entry(path, entry) for path in scope.allowed_paths for entry in item["changed_paths"])
        for identifier in item["families"]
    }
    canonical = {item["id"]: item for item in registry["families"]}
    assert mandatory.isdisjoint(context.get("elided_family_ids", []))
    assert mandatory <= rendered.keys()
    for identifier in mandatory:
        assert rendered[identifier]["invariant"] == canonical[identifier]["invariant"]
        assert rendered[identifier]["prevention_boundary"] == canonical[identifier]["prevention"]["boundary"]
    # Direct lineage is not a prompt. Maintain the old advisory preference
    # or grow exactly to the complete mandatory semantic floor.
    floor = [
        {"id": i, "invariant": canonical[i]["invariant"], "prevention_boundary": canonical[i]["prevention"]["boundary"]}
        for i in sorted(mandatory)
    ]
    floor_bytes = len(json.dumps(floor, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
    assert len(
        json.dumps(list(rendered.values()), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ) <= max(12_000, floor_bytes)


def test_852_preflight_security_dependency_closure_is_selected() -> None:
    """Every affected security consumer is in the existing pre-push regression obligation."""
    from hunter_ci_impact import applicable_obligations
    from hunter_workflow_state import load_preventive_obligations_with_derived

    root = Path(__file__).resolve().parents[1]
    obligations, error = load_preventive_obligations_with_derived(root)
    assert not error, error
    critical = {
        "tests/test_preflight_reuse_decision.py::test_rerun_with_new_run_attempt_uses_latest_attempt",
        "tests/test_connector_write_ingress.py::test_clone_capable_range_is_unaffected_while_no_grant_is_active",
        "tests/test_hma1_trusted_gate.py::test_hma1_trusted_validation_originates_from_default_branch",
        "tests/test_hma1_trusted_gate.py::test_hma1_candidate_workflow_and_test_tampering_prevents_reuse",
        "tests/test_hma1_trusted_gate.py::test_protected_changed_path_forces_fresh_decision",
        "tests/test_hma1_trusted_gate.py::test_852_structural_step_binds_actual_protected_base_and_candidate_head",
        "tests/test_hma1_trusted_gate.py::test_852_ordinary_tests_reuse_requires_valid_same_head_proof",
        "tests/test_connector_write_ingress.py::test_852_clone_tests_cannot_skip_trusted_admission_even_when_reuse_is_possible",
        "tests/test_engineering_context_authority.py::test_dependency_snapshot_prepared_once_before_compile_and_shared",
        "tests/test_engineering_context_authority.py::test_dependency_snapshot_rejects_changed_source_not_just_changed_head",
        "tests/test_engineering_context_authority.py::test_snapshot_rejects_real_revision_drift",
        "tests/test_engineering_context_authority.py::test_snapshot_rejects_retargeted_registry_root",
        "tests/test_engineering_context_authority.py::test_registry_growth_preserves_mandatory_invariants_or_fails_closed",
        "tests/test_engineering_context_authority.py::test_registered_equivalence_does_not_hide_mandatory_identity",
        "tests/test_engineering_context_authority.py::test_registered_scope_capacity_from_live_registry",
        "tests/test_hunter_ci_impact.py::test_registry_invariant_text_delta_reselects_budget_contract",
        "tests/test_engineering_context_authority.py::test_532_trusted_preflight_families_render_full",
    }
    for path in (
        "docs/DEFECT_REGISTRY.json",
        "scripts/hunter_validation_reuse.py",
        "scripts/hunter_preflight_reuse_decision.py",
        "scripts/hunter_governance_review_v2.py",
        "scripts/hunter_validation_receipt.py",
        ".github/workflows/hunter-trusted-preflight-upgrade.yml",
        "tests/test_hma1_trusted_gate.py",
        "tests/test_connector_write_ingress.py",
        "scripts/hunter_issue_agent_issuer.py",
        "src/hunter/evidence_intelligence/smart_prompt_routing.py",
    ):
        relevant = applicable_obligations(obligations, (path,))
        policy = next(item for item in relevant if item["id"] == "PO-532-TRUSTED-PREFLIGHT")
        assert critical <= set(policy["selectors"]), path
        ack = "tests/test_issue_agent_issuer.py::test_authorized_issue_acks_before_provider_completion"
        assert ack in policy["consumer_selectors"], path
        assert ack not in policy["selectors"], path
        resolver_ack = "tests/test_engineering_context_authority.py::test_production_issuer_resolver_ack_does_not_recapture_snapshot"
        assert resolver_ack in policy["consumer_selectors"], path
        assert resolver_ack not in policy["selectors"], path


def test_spm_compiles_indirect_consumer_invariant_from_same_dependency_closure(tmp_path: Path) -> None:
    import subprocess

    for directory in ("docs", "scripts"):
        (tmp_path / directory).mkdir()
    (tmp_path / "scripts/producer.py").write_text("VALUE = 1\n")
    (tmp_path / "scripts/consumer.py").write_text("from scripts.producer import VALUE\n")
    path = tmp_path / "docs/DEFECT_REGISTRY.json"
    path.write_text(json.dumps({"families": [_family("DFF-001", "scripts/consumer.py")]}))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    _commit_snapshot(tmp_path)
    result = EngineeringContextAuthority(registry_path=path).compile(
        ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/producer.py")
    )
    families = result["applicable_defect_families"]
    assert isinstance(families, list) and families
    family = families[0]
    assert isinstance(family, dict)
    assert family["id"] == "DFF-001"
    assert family["invariant"] == "invariant-DFF-001"


def test_dependency_snapshot_prepared_once_before_compile_and_shared(tmp_path: Path) -> None:
    import subprocess

    from hunter.evidence_intelligence import engineering_context_authority as eca

    (tmp_path / "docs").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/producer.py").write_text("VALUE = 1\n")
    (tmp_path / "scripts/consumer.py").write_text("from scripts.producer import VALUE\n")
    path = tmp_path / "docs/DEFECT_REGISTRY.json"
    path.write_text(json.dumps({"families": [_family("DFF-001", "scripts/consumer.py")]}))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    _commit_snapshot(tmp_path)
    before = eca._build_dependency_graph.cache_info().misses
    first = EngineeringContextAuthority(registry_path=path)
    assert eca._build_dependency_graph.cache_info().misses == before + 1
    second = EngineeringContextAuthority(registry_path=path)
    scope = _scope("scripts/producer.py")
    assert first.canonical_json(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope) == second.canonical_json(
        ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope
    )
    assert eca._build_dependency_graph.cache_info().misses == before + 1
    assert "DFF-001" in first.canonical_json(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope)
    impact = eca.dependency_impact(tmp_path, ("scripts/producer.py",))
    assert "scripts/consumer.py" in impact.affected_paths
    assert eca._build_dependency_graph.cache_info().misses == before + 1


def test_dependency_snapshot_rejects_changed_source_not_just_changed_head(tmp_path: Path) -> None:
    import subprocess

    (tmp_path / "docs").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/producer.py").write_text("VALUE = 1\n")
    consumer = tmp_path / "scripts/consumer.py"
    consumer.write_text("from scripts.producer import VALUE\n")
    path = tmp_path / "docs/DEFECT_REGISTRY.json"
    path.write_text(json.dumps({"families": [_family("DFF-001", "scripts/consumer.py")]}))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    _commit_snapshot(tmp_path)
    authority = EngineeringContextAuthority(registry_path=path)
    assert "DFF-001" in authority.canonical_json(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/producer.py"))
    import os

    original = consumer.stat()
    consumer.write_text("#" * (original.st_size - 1) + "\n")
    os.utime(consumer, ns=(original.st_atime_ns, original.st_mtime_ns))
    with pytest.raises(EngineeringContextAuthorityError, match="dependency snapshot changed"):
        authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/producer.py"))
    with pytest.raises(EngineeringContextAuthorityError, match="dependency snapshot changed"):
        EngineeringContextAuthority(registry_path=path).compile(
            ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/producer.py")
        )


def _commit_snapshot(root: Path, *, empty: bool = False) -> None:
    import subprocess

    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Snapshot fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "snapshot",
            "--no-verify",
            *(["--allow-empty"] if empty else []),
        ],
        cwd=root,
        check=True,
    )


@pytest.mark.parametrize("change", ["new-head", "unverifiable-head", "corrupt-head"])
def test_snapshot_rejects_real_revision_drift(tmp_path: Path, change: str) -> None:
    import subprocess

    (tmp_path / "docs").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/source.py").write_text("VALUE = 1\n")
    path = tmp_path / "docs/DEFECT_REGISTRY.json"
    path.write_text(json.dumps({"families": [_family("DFF-001", "scripts/source.py")]}))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    _commit_snapshot(tmp_path)
    old = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path)
    authority = EngineeringContextAuthority(registry_path=path)
    authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/source.py"))
    if change == "new-head":
        _commit_snapshot(tmp_path, empty=True)
        assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path) != old
    else:
        if change == "corrupt-head":
            (tmp_path / ".git" / "HEAD").write_text("not-a-valid-head\n")
        else:
            subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/missing"], cwd=tmp_path, check=True)
        assert subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=tmp_path, capture_output=True).returncode
    with pytest.raises(EngineeringContextAuthorityError, match="dependency snapshot changed|dependency HEAD"):
        authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/source.py"))
    if change != "new-head":
        from hunter.evidence_intelligence.engineering_context_authority import dependency_impact

        impact = dependency_impact(tmp_path, ("scripts/source.py",))
        assert impact.full_required
        assert impact.unknown_paths
        assert "scripts/source.py" in impact.affected_paths
        del authority
        with pytest.raises(EngineeringContextAuthorityError, match="dependency HEAD"):
            EngineeringContextAuthority(registry_path=path)


def test_production_issuer_resolver_ack_does_not_recapture_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from types import SimpleNamespace

    import test_issue_agent_issuer as wire

    from hunter.evidence_intelligence import engineering_context_authority as eca

    # Real resolver closure, HTTP edge, ECA, SPM, dispatch digest guard and ledger.
    # Only external GitHub/verified ledger reads are replaced with fixture data.
    wire._automation_keys.__wrapped__(monkeypatch)
    document = wire._authorization_document()
    signed = wire.SignedIssueAgentAuthorization.from_json(document)
    signer_dir = tmp_path / "signer"
    signer_dir.mkdir()
    evidence = wire._compiled_lineage_evidence(wire.Deployment(signer_dir), document)
    blocking = wire.BlockingFallback()
    deployment = wire.Deployment(tmp_path, fallback=blocking)
    issuer = wire.issuer
    trusted = SimpleNamespace(repository_id=1, trust=object())
    monkeypatch.setattr(issuer.control, "load_configuration", lambda *_: trusted)
    monkeypatch.setattr(issuer.control, "run_provenance", lambda *_: object())
    monkeypatch.setattr(issuer.control, "require_anchor", lambda *_: None)
    ledger_entry = SimpleNamespace(record=object(), index=0)
    monkeypatch.setattr(
        issuer.state, "GitLedgerStore", lambda *_a, **_kw: SimpleNamespace(read=lambda *_: ("head", [ledger_entry]))
    )
    monkeypatch.setattr(
        issuer.state,
        "verify_chain",
        lambda *_a, **_kw: SimpleNamespace(
            active=signed.authorization.authorization_id,
            authorizations={
                signed.authorization.authorization_id: SimpleNamespace(evidence={issuer.state.AUTHORIZED: evidence})
            },
        ),
    )
    reads: list[str] = []

    def read_knowledge(*_a: object, **_kw: object) -> tuple[str, object]:
        reads.append("read")
        return "head", object()

    monkeypatch.setattr(issuer.knowledge, "read", read_knowledge)
    monkeypatch.setattr(issuer.knowledge, "overlay_families", lambda *_: ())
    binding = issuer.production_lineage_binding(deployment.configuration, environ={"GITHUB_TOKEN": "fixture-only"})
    services = deployment.services(lineage_binding=binding)
    assert binding.resolve_context is not None
    captures: list[int] = []
    checks: list[int] = []
    match_snapshot = eca._snapshot_matches

    def checked(snapshot: eca._DependencySnapshot) -> bool:
        checks.append(1)
        return match_snapshot(snapshot)

    monkeypatch.setattr(eca, "_snapshot_matches", checked)
    capture = eca._capture_dependency_snapshot

    def counted(root: Path, tracked_paths: tuple[str, ...] | None = None) -> eca._DependencySnapshot:
        captures.append(1)
        return capture(root, tracked_paths)

    monkeypatch.setattr(eca, "_capture_dependency_snapshot", counted)
    hook = wire.Webhook(services)
    try:
        start = time.monotonic()
        status, body = hook.post(document.encode())
        elapsed = time.monotonic() - start
        assert status == 200, body
        assert elapsed < 2.0, elapsed
        assert reads == ["read"]
        assert not captures, f"request rebuilt {len(captures)} full snapshots"
        assert len(checks) == 2, "prompt and independent digest both require exact bytes"
        print(f"Production resolver ACK: {elapsed:.6f}s, full captures: {len(captures)}, exact checks: {len(checks)}")
        assert blocking.started.wait(timeout=2)
        assert services.ledger.entry(signed.authorization.authorization_id).state == "DISPATCHED"
    finally:
        blocking.release.set()
        hook.close()


def test_snapshot_rejects_retargeted_registry_root(tmp_path: Path) -> None:
    import subprocess

    root = tmp_path / "first"
    (root / "docs").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "scripts/source.py").write_text("VALUE = 1\n")
    (root / "docs/DEFECT_REGISTRY.json").write_text(json.dumps({"families": [_family("DFF-001", "scripts/source.py")]}))
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    _commit_snapshot(root)
    second = tmp_path / "second"
    # Clone committed content through Git rather than copying the live object
    # store, whose automatic maintenance lock may disappear mid-copy.
    subprocess.run(["git", "clone", "--no-local", "-q", str(root), str(second)], check=True)
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root) == subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=second
    )
    link = tmp_path / "active"
    link.symlink_to(root, target_is_directory=True)
    authority = EngineeringContextAuthority(registry_path=link / "docs/DEFECT_REGISTRY.json")
    authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/source.py"))
    link.unlink()
    link.symlink_to(second, target_is_directory=True)
    with pytest.raises(EngineeringContextAuthorityError, match="dependency snapshot changed"):
        authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("scripts/source.py"))


def test_registry_growth_preserves_mandatory_invariants_or_fails_closed(tmp_path: Path) -> None:
    """Optional detail may yield; registered direct obligations cannot lose their rule."""
    path = tmp_path / "DEFECT_REGISTRY.json"
    target = "scripts/critical.py"
    mandatory_ids = ("DFF-A", "DFF-B")
    optional = [_family(f"DFF-Z{i:02d}", target, invariant=_LONG_INVARIANT) for i in range(24)]
    for growth in (0, 1000, 2500, 5000):
        required = [
            _family(identifier, target, invariant=f"{identifier}: " + "x" * (2000 + growth))
            for identifier in mandatory_ids
        ]
        payload = {
            "version": 1,
            "families": [*required, *optional],
            "preventive_obligations": [
                {
                    "id": "PO-TEST",
                    "families": list(mandatory_ids),
                    "changed_paths": [target],
                    "finding_ids": ["fixture"],
                    "selectors": ["tests/test_example.py::test_example"],
                }
            ],
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        authority = EngineeringContextAuthority(registry_path=path)
        if growth == 5000:
            with pytest.raises(EngineeringContextAuthorityError, match="mandatory.*budget"):
                authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope(target), budget_bytes=12_000)
        result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope(target))
        rendered = cast(list[dict[str, object]], result["applicable_defect_families"])
        by_id = {item["id"]: item for item in rendered}
        for family in required:
            assert by_id[family["id"]]["invariant"] == family["invariant"]
            assert by_id[family["id"]]["prevention_boundary"] == "review"
        assert set(mandatory_ids).isdisjoint(cast(list[str], result.get("elided_family_ids", [])))
        floor = [{"id": f["id"], "invariant": f["invariant"], "prevention_boundary": "review"} for f in required]
        floor_bytes = len(json.dumps(floor, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
        assert len(json.dumps(rendered, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()) <= max(
            12_000, floor_bytes
        )
        if growth == 5000:
            assert set(by_id) == set(mandatory_ids)
            assert set(cast(list[str], result["elided_family_ids"])) == {f["id"] for f in optional}
            assert cast(dict[str, object], result["dependency_coverage"])["full_execution_required"] is True


def test_registered_equivalence_does_not_hide_mandatory_identity(tmp_path: Path) -> None:
    target = "scripts/critical.py"
    required = [
        _family("DFF-A", target, invariant="first independently required rule", equivalence_class="shared"),
        _family("DFF-B", target, invariant="second independently required rule", equivalence_class="shared"),
    ]
    path = tmp_path / "DEFECT_REGISTRY.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "families": required,
                "preventive_obligations": [
                    {
                        "id": "PO-TEST",
                        "families": ["DFF-A", "DFF-B"],
                        "changed_paths": [target],
                        "finding_ids": ["fixture"],
                        "selectors": ["tests/test_example.py::test_example"],
                    }
                ],
            }
        )
    )
    result = EngineeringContextAuthority(registry_path=path).compile(
        ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope(target)
    )
    rendered = {item["id"]: item for item in cast(list[dict[str, object]], result["applicable_defect_families"])}
    assert all(rendered[family["id"]]["invariant"] == family["invariant"] for family in required)


def test_registered_scope_capacity_from_live_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Live Trusted knowledge is complete across actual signed prompt stages.

    Combined semantic knowledge may grow beyond one prompt. Verify the exact
    mandatory scope from the registry independently and measure each delivered
    unit, without any model/provider-specific capacity witness.
    """
    import hashlib

    from hunter.evidence_intelligence.smart_prompt_routing import (
        PromptAutomationVerifier,
        PromptTaskRequest,
        adaptive_digest,
        decode_adaptive_rules,
        validate_adaptive_manifest,
    )
    from hunter.task_scope import path_matches_scope_entry

    root = Path(__file__).resolve().parents[1]
    registry = json.loads((root / "docs/DEFECT_REGISTRY.json").read_text())
    obligations = registry["preventive_obligations"]
    families = {family["id"]: family for family in registry["families"]}

    def required(paths: tuple[str, ...]) -> set[str]:
        return {
            identifier
            for obligation in obligations
            if any(path_matches_scope_entry(path, entry) for path in paths for entry in obligation["changed_paths"])
            for identifier in obligation["families"]
        }

    def floor(ids: set[str]) -> int:
        records = [
            {
                "id": identifier,
                "invariant": families[identifier]["invariant"],
                "prevention_boundary": families[identifier]["prevention"]["boundary"],
            }
            for identifier in sorted(ids)
        ]
        return len(json.dumps(records, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())

    paths = {path for obligation in obligations for path in obligation["changed_paths"]}
    assert paths
    for path in sorted(paths):
        assert required((path,)) and required((path,)) <= families.keys(), path

    trusted = next(obligation for obligation in obligations if obligation["id"] == "PO-532-TRUSTED-PREFLIGHT")
    trusted_paths = tuple(trusted["changed_paths"])
    mandatory = required(trusted_paths)
    scope = _scope(*trusted_paths)
    authority = EngineeringContextAuthority()
    result = authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope)
    rendered = cast(list[dict[str, object]], result["applicable_defect_families"])
    by_id = {entry["id"]: entry for entry in rendered}
    for identifier in mandatory:
        assert by_id[identifier]["invariant"] == families[identifier]["invariant"]
        assert by_id[identifier]["prevention_boundary"] == families[identifier]["prevention"]["boundary"]
    assert mandatory.isdisjoint(cast(list[str], result.get("elided_family_ids", [])))
    assert len(json.dumps(rendered, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()) <= max(
        12_000, floor(mandatory)
    )

    # The production route derives its physical budget from verified runtime
    # capacity; growing live knowledge is not required to fit the legacy
    # compatibility profile. This is a synthetic capacity witness, not a
    # claim about any available production model.
    from test_smart_prompt_machine_phase_a_integration import NOW

    capacity = _fixture_runtime_capacity(NOW)
    machine = _capacity_machine(monkeypatch, tmp_path, authority, runtime_capacity=capacity)
    required_text = "Retain every mandatory Trusted prevention rule and exact owner scope."
    contract = {
        "source_sha256": "1" * 64,
        "contract_sha256": "2" * 64,
        "objective": required_text,
        "required_text": required_text,
        "sections": [
            {
                "start": 0,
                "end": len(required_text.encode()),
                "sha256": hashlib.sha256(required_text.encode()).hexdigest(),
                "paths": [],
            }
        ],
    }
    task = json.dumps(
        {
            "issue_body": required_text,
            "execution_contract": {k: v for k, v in contract.items() if k != "required_text"},
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    request = PromptTaskRequest(
        document_id="document-1",
        execution_owner_id=scope.task_id,
        task_key=ENGINEERING_IMPLEMENT_TASK_KEY,
        task_text=task,
    )
    delivery = machine.compile_adaptive(request, implementation_scope=scope, execution_contract=contract)
    validate_adaptive_manifest(delivery.manifest, scope)
    assert delivery.manifest["runtime_capacity"] == capacity.document()
    assert mandatory <= delivery.manifest["required_rules"].keys()
    budget = delivery.manifest["available_input_bytes"]
    assert budget == capacity.maximum_prompt_bytes
    received: dict[str, set[str]] = {path: set() for path in trusted_paths}
    measured = []
    verifier = PromptAutomationVerifier.from_environment()
    for unit, record in zip(delivery.units, delivery.manifest["units"], strict=True):
        unit.envelope.verify_issuer_signature(verifier)
        artifact = unit.compilation.orchestration.build_result.prompt_artifact
        assert artifact is not None
        assert 0 < artifact.measured_size_bytes == len(artifact.content.encode()) == record["prompt_bytes"] <= budget
        assert hashlib.sha256(artifact.content.encode()).hexdigest() == record["prompt_sha256"]
        assert unit.envelope.envelope_id == record["envelope_id"]
        assert unit.envelope.build_record_id == record["build_record_id"]
        objective = json.loads(artifact.content.split("\nOBJECTIVE\n", 1)[1].split("\n\nAUTHORITY\n", 1)[0])
        assert json.loads(objective["untrusted_user_task"])["execution_contract"]["objective"] == required_text
        context = objective["governed_prevention_context"]
        assert context["owner_required_source"] == required_text
        assert adaptive_digest(context) == record["context_sha256"]
        assert context["scope_base_sha"] == scope.base_sha
        assert context["evaluation_paths"] == record["paths"]
        assert context["scope_allowed_paths"] == record["write_paths"]
        rules = {row["id"]: row for row in decode_adaptive_rules(context)}
        assert set(rules) == set(record["rule_ids"]) | set(record["advisory_delivered_ids"])
        for identifier, rule in rules.items():
            assert rule["invariant"] == families[identifier]["invariant"]
            assert rule["prevention_boundary"] == families[identifier]["prevention"]["boundary"]
        for path in record["paths"]:
            received[path].update(record["rule_ids"])
        measured.append(artifact.measured_size_bytes)
    assert all(required((path,)) <= received[path] for path in trusted_paths)
    assert mandatory <= set().union(*received.values())
    assert set(received) == {path for record in delivery.manifest["units"] for path in record["paths"]}
    print(
        f"Live Trusted staged witness: {len(trusted_paths)} paths, {len(mandatory)} mandatory families, "
        f"{floor(mandatory)} semantic bytes, {len(measured)} signed units, "
        f"max measured bytes {max(measured)} / per-unit budget {budget}"
    )


def _fixture_runtime_capacity(now: datetime) -> VerifiedRuntimeCapacity:
    """Explicit synthetic runtime fact, never a production capacity attestation."""
    return VerifiedRuntimeCapacity(
        model_identity="fixture-only/model@1",
        runtime_identity="fixture-only/runtime@1",
        tokenizer_identity="fixture-only/byte-tokenizer@1",
        context_tokens=100_000,
        effective_context_tokens=95_000,
        overhead_tokens=10_000,
        response_tokens=20_000,
        tokens_per_utf8_byte_upper_bound=1,
        evidence_sha256="1" * 64,
        invocation_sha256="2" * 64,
        observed_at=(now - timedelta(minutes=1)).isoformat(),
        valid_until=(now + timedelta(minutes=1)).isoformat(),
    )


def _capacity_machine(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authority: EngineeringContextAuthority,
    *,
    runtime_capacity: VerifiedRuntimeCapacity | None = None,
) -> SmartPromptMachine:
    """Use real canonical compiler, source-handling authority and signed envelope."""

    from evidence_pre_model_source_handling_fixture import source_handling_authority
    from test_smart_prompt_machine_phase_a_integration import NOW, _document, _span

    from hunter.evidence_intelligence.repository import EvidenceIntelligenceRepository
    from hunter.evidence_intelligence.smart_prompt_routing import (
        ENGINEERING_IMPLEMENT_PROFILE,
        ENGINEERING_IMPLEMENT_ROUTE,
        PromptMachineProfileRegistry,
        PromptTaskRouteRegistry,
    )

    class Clock:
        def now(self) -> datetime:
            return NOW

    monkeypatch.setenv("HUNTER_PROMPT_AUTOMATION_SIGNING_KEY", "11" * 32)
    monkeypatch.setenv(
        "HUNTER_PROMPT_AUTOMATION_VERIFYING_KEY", "d04ab232742bb4ab3a1368bd4615e4e6d0224ab71a016baf8520a332c9778737"
    )
    repository = EvidenceIntelligenceRepository(tmp_path / "capacity.sqlite")
    repository.save_document(_document())
    repository.save_span(_span("span-a", "governed context", 0))
    profile = runtime_engineering_profile(runtime_capacity) if runtime_capacity else ENGINEERING_IMPLEMENT_PROFILE
    profiles = PromptMachineProfileRegistry((profile,))
    routes = PromptTaskRouteRegistry((ENGINEERING_IMPLEMENT_ROUTE,), profiles=profiles)
    return SmartPromptMachine(
        repository=repository,
        profiles=profiles,
        routes=routes,
        source_handling_resolver=lambda document_id, cutoff: source_handling_authority(
            document_id=document_id, cutoff=cutoff
        ),
        engineering_context_authority=authority,
        clock=Clock(),
        runtime_capacity=runtime_capacity,
    )


def _capacity_prompt(
    machine: SmartPromptMachine, scope: TaskScopeContract, task: str, *, expected_budget: int = 28_672
) -> tuple[PromptTaskCompilationResult, dict[str, Any]]:
    import hashlib

    from hunter.evidence_intelligence.smart_prompt_routing import PromptAutomationVerifier, PromptTaskRequest

    result = machine.compile_task(
        PromptTaskRequest(
            document_id="document-1",
            execution_owner_id=scope.task_id,
            task_key=ENGINEERING_IMPLEMENT_TASK_KEY,
            task_text=task,
        ),
        implementation_scope=scope,
    )
    artifact = result.compilation.orchestration.build_result.prompt_artifact
    assert artifact is not None
    content = artifact.content
    assert result.compilation.orchestration.build_result.allocation.available_input_bytes == expected_budget
    assert len(content.encode("utf-8")) == artifact.measured_size_bytes <= expected_budget
    assert hashlib.sha256(content.encode("utf-8")).hexdigest() == artifact.content_hash
    result.envelope.verify_issuer_signature(PromptAutomationVerifier.from_environment())
    assert result.envelope.build_record_id == result.compilation.manifest.build_record_id
    objective = content.split("\nOBJECTIVE\n", 1)[1].split("\n\nAUTHORITY\n", 1)[0]
    decoded = json.loads(objective)
    if "governed_prevention_context" in decoded:
        assert set(decoded) == {"untrusted_user_task", "governed_prevention_context"}
        assert decoded["untrusted_user_task"] == task
        recovered = decoded
    else:
        recovered = json.loads(decoded["untrusted_user_task"])
        assert recovered["untrusted_task"] == task
    assert recovered["governed_prevention_context"]["scope_base_sha"] == scope.base_sha
    return result, cast(dict[str, Any], recovered["governed_prevention_context"])


def test_step2a_real_scope_invariants_reach_actual_agent_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = Path(__file__).resolve().parents[1]
    registry = json.loads((root / "docs/DEFECT_REGISTRY.json").read_text())
    paths = (
        ".github/workflows/hunter-knowledge-learning.yml",
        ".github/workflows/hunter-issue-agent-knowledge.yml",
        "scripts/hunter_issue_agent_lifecycle.py",
        "scripts/hunter_collect_learning_observations.py",
        "scripts/hunter_collect_sonar_observations.py",
        "scripts/hunter_github_transport.py",
        "src/hunter/automation/issue_agent_control.py",
        "docs/DEFECT_REGISTRY.json",
        ".hunter/pre-ready-hostile-review.json",
        "tests/test_hunter_knowledge_learning_workflow.py",
        "tests/test_issue_agent_workflows.py",
        "tests/test_merge_readiness_refresh_contract.py",
        "tests/test_issue_agent_lifecycle_cli_contract.py",
        "tests/test_knowledge_event_ingestion.py",
        "tests/test_issue_agent_knowledge.py",
        "tests/test_knowledge_receipt_mutable_check.py",
        "tests/test_hunter_github_transport.py",
        "tests/test_issue_agent_control.py",
        "tests/test_sonar_learning_observations.py",
        "tests/test_dpm_escape_prevention.py",
    )
    scope = TaskScopeContract(
        task_id="issue-532-knowledge-step-2a",
        branch_pattern="issue-532-knowledge-step-2a",
        base_sha="0598211d9d202870addea8b1e0d20a2c2ade197d",
        allowed_paths=paths,
        prohibited_paths=("config", "configs"),
    )
    mandatory = EngineeringContextAuthority._mandatory_family_ids(registry, paths)
    assert len(mandatory) >= 17
    from test_smart_prompt_machine_phase_a_integration import NOW

    capacity = _fixture_runtime_capacity(NOW)
    machine = _capacity_machine(monkeypatch, tmp_path, EngineeringContextAuthority(), runtime_capacity=capacity)
    result, context = _capacity_prompt(
        machine,
        scope,
        'Preserve publisher "identity", exact HEAD/Base, دانسته‌ها\n and budget.',
        expected_budget=capacity.maximum_prompt_bytes,
    )
    assert result.envelope.profile_identity == runtime_engineering_profile(capacity).profile_identity
    rendered = {item["id"]: item for item in context["applicable_defect_families"]}
    for family in registry["families"]:
        if family["id"] in mandatory:
            assert rendered[family["id"]]["invariant"] == family["invariant"]
            assert rendered[family["id"]]["prevention_boundary"] == family["prevention"]["boundary"]
    assert mandatory.isdisjoint(context.get("elided_family_ids", []))
    print(f"Step 2a: {len(mandatory)} mandatory invariants preserved in actual artifact")


@pytest.mark.parametrize("size", [15_000, 18_000, 22_000])
def test_spm_capacity_grows_exact_knowledge_within_unchanged_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, size: int
) -> None:
    import hashlib

    target = "scripts/capacity.py"
    family = _family("DFF-CAPACITY", target, invariant='ثبات "exact"\n\\ ' + "x" * size)
    registry = tmp_path / "DEFECT_REGISTRY.json"
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "families": [family],
                "preventive_obligations": [
                    {
                        "id": "PO-CAPACITY",
                        "families": ["DFF-CAPACITY"],
                        "changed_paths": [target],
                        "finding_ids": ["fixture"],
                        "selectors": ["tests/test_example.py::test_example"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    machine = _capacity_machine(monkeypatch, tmp_path, EngineeringContextAuthority(registry_path=registry))
    result, context = _capacity_prompt(machine, _scope(target), 'Retain the complete "rule"\n without a reference.')
    assert context["applicable_defect_families"][0]["invariant"] == family["invariant"]
    expected = hashlib.sha256(
        json.dumps(
            [{"id": "DFF-CAPACITY", "rule": family}], sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    assert context["selected_prevention_rules_sha256"] == expected
    assert result.envelope.build_record_id == result.compilation.manifest.build_record_id


def test_spm_capacity_refuses_whole_prompt_overflow_without_truncating_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = "scripts/capacity.py"
    registry = tmp_path / "DEFECT_REGISTRY.json"
    family = _family("DFF-CAPACITY", target, invariant="x" * 19_000)
    registry.write_text(
        json.dumps(
            {
                "version": 1,
                "families": [family],
                "preventive_obligations": [
                    {
                        "id": "PO-CAPACITY",
                        "families": ["DFF-CAPACITY"],
                        "changed_paths": [target],
                        "finding_ids": ["fixture"],
                        "selectors": ["tests/test_example.py::test_example"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    machine = _capacity_machine(monkeypatch, tmp_path, EngineeringContextAuthority(registry_path=registry))
    with pytest.raises(PromptTaskUnreadyError) as raised:
        _capacity_prompt(machine, _scope(target), '"\\' * 4_000)
    _assert_capacity_refusal(raised.value)


def _assert_capacity_refusal(error: PromptTaskUnreadyError) -> None:
    assert error.outcome == "INSUFFICIENT_BUDGET"
    assert error.prompt_artifact_id is None
    assert "INSUFFICIENT_BUDGET" in error.reason_codes
    assert error.preflight_size_bytes is not None
    assert error.preflight_size_bytes > error.available_input_bytes == 28_672
    assert error.task_key == ENGINEERING_IMPLEMENT_TASK_KEY
    assert error.route_id == "engineering-implement-route"
    assert error.profile_id == "engineering-implement"
    assert isinstance(error.__cause__, EngineeringContextAuthorityError)
    assert error.__cause__.reason_code == "PREVENTION_CONTEXT_BUDGET_EXCEEDED"


def test_spm_capacity_does_not_mask_non_budget_eca_refusal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    registry = _registry(tmp_path, [_family("DFF-TEST"), _family("DFF-TEST")])
    machine = _capacity_machine(monkeypatch, tmp_path, EngineeringContextAuthority(registry_path=registry))
    with pytest.raises(EngineeringContextAuthorityError, match="duplicate defect family") as raised:
        _capacity_prompt(machine, _scope("src/hunter/"), "Preserve authority errors.")
    assert raised.value.reason_code == "DUPLICATE_DEFECT_FAMILY"


def test_spm_capacity_growth_retains_each_distinct_rule_and_rejects_real_overflow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = "scripts/capacity.py"
    registry = tmp_path / "DEFECT_REGISTRY.json"
    previous_digest = None
    for count in (12, 16, 20, 32):
        required = [
            _family(f"DFF-C{i:02d}", target, invariant=f"Rule {i}: " + "ر" * 480 + ' "strict"\n\\')
            for i in range(count)
        ]
        registry.write_text(
            json.dumps(
                {
                    "version": 1,
                    "families": required,
                    "preventive_obligations": [
                        {
                            "id": "PO-CAPACITY",
                            "families": [f["id"] for f in required],
                            "changed_paths": [target],
                            "finding_ids": ["fixture"],
                            "selectors": ["tests/test_example.py::test_example"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        env = tmp_path / f"case-{count}"
        env.mkdir()
        authority = EngineeringContextAuthority(registry_path=registry)
        scope = _scope(target)
        semantic = json.loads(authority.canonical_json(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope))
        direct_by_id = {i["id"]: i for i in semantic["applicable_defect_families"]}
        assert set(direct_by_id) == {f["id"] for f in required}
        assert all(
            direct_by_id[f["id"]]["invariant"] == f["invariant"]
            and direct_by_id[f["id"]]["prevention_boundary"] == "review"
            for f in required
        )
        assert not semantic.get("elided_family_ids")
        machine = _capacity_machine(monkeypatch, env, authority)
        if count == 32:
            with pytest.raises(PromptTaskUnreadyError) as raised:
                _capacity_prompt(machine, _scope(target), "Keep every exact invariant.")
            _assert_capacity_refusal(raised.value)
            continue
        result, context = _capacity_prompt(machine, _scope(target), "Keep every exact invariant.")
        by_id = {item["id"]: item for item in context["applicable_defect_families"]}
        assert set(by_id) == {f["id"] for f in required}
        assert all(by_id[f["id"]]["invariant"] == f["invariant"] for f in required)
        assert not context.get("elided_family_ids")
        assert semantic["selected_prevention_rules_sha256"] == context["selected_prevention_rules_sha256"]
        assert previous_digest != context["selected_prevention_rules_sha256"]
        previous_digest = context["selected_prevention_rules_sha256"]
        artifact = result.compilation.orchestration.build_result.prompt_artifact
        assert artifact is not None
        print(f"capacity growth: {count} exact invariants, artifact {artifact.measured_size_bytes}/28672 bytes")


def test_spm_capacity_rejects_profile_budget_substitution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from dataclasses import replace

    from hunter.evidence_intelligence.smart_prompt_routing import (
        ENGINEERING_IMPLEMENT_PROFILE,
        ENGINEERING_IMPLEMENT_ROUTE,
        PromptMachineProfileRegistry,
        PromptTaskAuthorityError,
        PromptTaskRouteRegistry,
    )

    machine = _capacity_machine(
        monkeypatch,
        tmp_path,
        EngineeringContextAuthority(registry_path=_registry(tmp_path, [_family("DFF-TEST")])),
    )
    profile = replace(
        ENGINEERING_IMPLEMENT_PROFILE,
        capability=replace(ENGINEERING_IMPLEMENT_PROFILE.capability, maximum_input_bytes=65536),
    )
    profiles = PromptMachineProfileRegistry((profile,))
    machine._profiles = profiles
    machine._routes = PromptTaskRouteRegistry((ENGINEERING_IMPLEMENT_ROUTE,), profiles=profiles)
    with pytest.raises(PromptTaskAuthorityError, match="governed profile identity mismatch"):
        _capacity_prompt(machine, _scope("src/hunter/"), "Attempt to enlarge governed profile.")


def test_snapshot_byte_reader_rejects_replaced_leaf_and_parent(tmp_path: Path) -> None:
    from hunter.evidence_intelligence import engineering_context_authority as eca

    root = tmp_path / "repo"
    sources = root / "scripts"
    sources.mkdir(parents=True)
    file = sources / "source.py"
    file.write_text("VALUE = 1\n")
    root = root.resolve()
    # Both scans independently read bytes, even if the leaf has the same size
    # and the parent-resolution cache was used earlier during that scan.
    first: dict[str, str | None] = {}
    second: dict[str, str | None] = {}
    assert eca._read_dependency_source(root, "scripts/source.py", first) == "VALUE = 1\n"
    file.write_text("VALUE = 2\n")
    assert eca._read_dependency_source(root, "scripts/source.py", second) == "VALUE = 2\n"
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "source.py"
    target.write_text("VALUE = 2\n")
    file.unlink()
    file.symlink_to(target)
    assert eca._read_dependency_source(root, "scripts/source.py", {}) is None
    file.unlink()
    sources.rmdir()
    sources.symlink_to(outside, target_is_directory=True)
    assert eca._read_dependency_source(root, "scripts/source.py", {}) is None


def test_snapshot_byte_reader_preserves_bounds_and_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hunter.evidence_intelligence import engineering_context_authority as eca

    root = tmp_path.resolve()
    source = root / "source.py"
    source.write_bytes(b"a" * 2_000_000)
    assert eca._read_dependency_source(root, "source.py", {}) == "a" * 2_000_000
    source.write_bytes(b"a" * 2_000_001)
    assert eca._read_dependency_source(root, "source.py", {}) is None
    source.write_bytes(b"\xff")
    assert eca._read_dependency_source(root, "source.py", {}) is None

    # A size sampled before reading is never accepted as a content proof.
    # This models a file that has grown since the descriptor's fstat.
    import stat
    from types import SimpleNamespace

    with monkeypatch.context() as patch:
        patch.setattr(eca.os, "fstat", lambda _fd: SimpleNamespace(st_mode=stat.S_IFREG, st_size=1))
        source.write_bytes(b"exact changed bytes")
        assert eca._read_dependency_source(root, "source.py", {}) == "exact changed bytes"
        source.write_bytes(b"a" * 2_000_001)
        assert eca._read_dependency_source(root, "source.py", {}) is None


def test_indexed_path_intersection_matches_canonical_predicate() -> None:
    from hunter.evidence_intelligence import engineering_context_authority as eca

    paths = (
        "",
        "/",
        "scripts/",
        "scripts",
        "scripts/sub/file.py",
        "scripts-other.py",
        "src/a",
        "src/a/b/",
        "src/ab",
        ".github/",
        ".github/workflows/test.yml",
        "scripts/sub",
        "scripts/sub/other.py",
        "missing",
        "/root/path",
        "a//b",
    )
    for start in range(len(paths) + 1):
        for stop in range(start, len(paths) + 1):
            affected = paths[start:stop]
            members = frozenset(path.rstrip("/") for path in affected)
            ordered = tuple(sorted(members))
            for path in paths:
                assert eca._intersects_path_index(path, ordered, members) == any(
                    eca._path_intersects(path, entry) for entry in affected
                )


def test_adaptive_direct_semantic_growth_preserves_explicit_budget(tmp_path: Path) -> None:
    """One semantic lineage projection grows without an invented transport limit."""
    from hunter.evidence_intelligence.engineering_context_authority import (
        DEFAULT_PREVENTION_CONTEXT_MAX_BYTES,
        EngineeringContextBudgetError,
    )

    target = "scripts/capacity.py"
    registry = tmp_path / "DEFECT_REGISTRY.json"
    previous_digest = None
    for count in (8, 16, 24, 40):
        required = [
            _family(f"DFF-G{i:02d}", target, invariant=f"Rule {i}: " + "ر" * 480 + ' "strict"\n\\')
            for i in range(count)
        ]
        optional = _family("DFF-OPTIONAL", target, invariant="optional distinct knowledge")
        document = {
            "version": 1,
            "families": [*required, optional],
            "preventive_obligations": [
                {
                    "id": "PO-GROWTH",
                    "families": [f["id"] for f in required],
                    "changed_paths": [target],
                    "finding_ids": ["fixture"],
                    "selectors": ["tests/test_example.py::test_example"],
                }
            ],
        }
        registry.write_text(json.dumps(document), encoding="utf-8")
        scope = _scope(target)
        authority = EngineeringContextAuthority(registry_path=registry)
        direct = authority.canonical_json(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope)
        actual = json.loads(direct)
        by_id = {i["id"]: i for i in actual["applicable_defect_families"]}
        required_ids = {f["id"] for f in required}
        assert required_ids <= by_id.keys()
        assert all(
            by_id[f["id"]]["invariant"] == f["invariant"] and by_id[f["id"]]["prevention_boundary"] == "review"
            for f in required
        )
        assert required_ids.isdisjoint(actual.get("elided_family_ids", []))
        assert previous_digest != actual["selected_prevention_rules_sha256"]
        previous_digest = actual["selected_prevention_rules_sha256"]
        floor = len(
            json.dumps(
                [{"id": f["id"], "invariant": f["invariant"], "prevention_boundary": "review"} for f in required],
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        )
        if floor <= DEFAULT_PREVENTION_CONTEXT_MAX_BYTES:
            # Existing previously authorized lineage remains byte identical.
            assert direct == authority.canonical_json(
                ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope, budget_bytes=DEFAULT_PREVENTION_CONTEXT_MAX_BYTES
            )
        else:
            assert set(by_id) == required_ids
            assert actual["elided_family_ids"] == ["DFF-OPTIONAL"]
            assert actual["dependency_coverage"]["full_execution_required"] is True
            with pytest.raises(EngineeringContextBudgetError, match="mandatory.*budget"):
                authority.canonical_json(
                    ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope, budget_bytes=DEFAULT_PREVENTION_CONTEXT_MAX_BYTES
                )
        assert direct == authority.canonical_json(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope)


def test_adaptive_direct_cannot_substitute_for_explicit_prompt_measurement(tmp_path: Path) -> None:
    authority = EngineeringContextAuthority(registry_path=_registry(tmp_path, [_family("DFF-001")]))
    with pytest.raises(EngineeringContextAuthorityError, match="explicit.*budget"):
        authority.compile(ENGINEERING_IMPLEMENT_TASK_KEY, scope=_scope("src/hunter/"), context_size=lambda _context: 1)


def test_adaptive_combined_trusted_scope_reaches_real_prompt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    registry = json.loads((root / "docs/DEFECT_REGISTRY.json").read_text())
    trusted = next(o for o in registry["preventive_obligations"] if o["id"] == "PO-532-TRUSTED-PREFLIGHT")
    scope = _scope(*trusted["changed_paths"])
    authority = EngineeringContextAuthority()
    mandatory = authority._mandatory_family_ids(registry, scope.allowed_paths)
    canonical = {f["id"]: f for f in registry["families"]}
    # This is the runtime-bound production route, not the historical fixed
    # compatibility profile. Use the same explicit fixture capacity witness
    # as the combined issuer test; the signed model contract determines budget.
    from test_smart_prompt_machine_phase_a_integration import NOW

    capacity = _fixture_runtime_capacity(NOW)
    actual, context = _capacity_prompt(
        _capacity_machine(monkeypatch, tmp_path, authority, runtime_capacity=capacity),
        scope,
        "Retain exact Trusted prevention knowledge and scope.",
        expected_budget=capacity.maximum_prompt_bytes,
    )
    assert actual.envelope.profile_identity == runtime_engineering_profile(capacity).profile_identity
    by_id = {i["id"]: i for i in context["applicable_defect_families"]}
    assert all(
        by_id[i]["invariant"] == canonical[i]["invariant"]
        and by_id[i]["prevention_boundary"] == canonical[i]["prevention"]["boundary"]
        for i in mandatory
    )
    assert not mandatory.intersection(context.get("elided_family_ids", []))
    direct = json.loads(authority.canonical_json(ENGINEERING_IMPLEMENT_TASK_KEY, scope=scope))
    assert direct["selected_prevention_rules_sha256"] == context["selected_prevention_rules_sha256"]
    assert direct["execution_discipline"] == context["execution_discipline"]
    assert any("Minimum Necessary Complexity" in rule for rule in context["execution_discipline"])
    assert {i["id"] for i in direct["applicable_defect_families"]} >= mandatory
    assert actual.envelope.build_record_id == actual.compilation.manifest.build_record_id


def test_adaptive_combined_trusted_scope_issuer_preserves_signed_lineage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Actual existing issuer path must not reintroduce the direct array cap."""
    import test_issue_agent_issuer as wire

    root = Path(__file__).resolve().parents[1]
    registry = json.loads((root / "docs/DEFECT_REGISTRY.json").read_text())
    trusted = next(o for o in registry["preventive_obligations"] if o["id"] == "PO-532-TRUSTED-PREFLIGHT")
    fixture_scope = {
        "branch_pattern": "issue-*",
        "base_ref": "main",
        "base_sha": "a" * 40,
        "allowed_paths": trusted["changed_paths"],
        "prohibited_paths": [],
    }

    def scoped_issue(body: str) -> str:
        return body + "\n<!-- hunter-task-scope-v1\n" + json.dumps(fixture_scope, separators=(",", ":")) + "\n-->"

    # Existing signed fixture authorization/source handling only, not a new
    # authority, key or provider call. Real combined scope changes lineage.
    monkeypatch.setattr(wire, "issue_body_with_scope", scoped_issue)
    wire._automation_keys.__wrapped__(monkeypatch)
    body = "Preserve exact Trusted/Admission invariants and all governed scope boundaries."
    document = wire._authorization_document(body=body)
    deployment = wire.Deployment(tmp_path, body=body)
    # Exercise the historical signed issuer fixture with the same explicit
    # runtime-bound profile as the authorized composition, not the fixed
    # historical ceiling or a production attestation.
    from hunter.evidence_intelligence.smart_prompt_routing import (
        ENGINEERING_IMPLEMENT_ROUTE,
        ENGINEERING_REVIEW_FIX_PROFILE,
        ENGINEERING_REVIEW_FIX_ROUTE,
        PromptMachineProfileRegistry,
        PromptTaskRouteRegistry,
    )

    capacity = _fixture_runtime_capacity(deployment.clock.now())
    profiles = PromptMachineProfileRegistry((ENGINEERING_REVIEW_FIX_PROFILE, runtime_engineering_profile(capacity)))
    routes = PromptTaskRouteRegistry((ENGINEERING_REVIEW_FIX_ROUTE, ENGINEERING_IMPLEMENT_ROUTE), profiles=profiles)
    monkeypatch.setattr(wire, "ISSUE_AGENT_PROFILE_REGISTRY", profiles)
    monkeypatch.setattr(wire, "ISSUE_AGENT_ROUTE_REGISTRY", routes)
    monkeypatch.setattr(
        wire, "SmartPromptMachine", lambda **kwargs: SmartPromptMachine(**kwargs, runtime_capacity=capacity)
    )
    signed = wire.SignedIssueAgentAuthorization.from_json(document)
    evidence = wire._compiled_lineage_evidence(deployment, document)
    services = deployment.services(lineage_binding=wire._binding_for_evidence(evidence))
    prepared = wire.issuer.prepare_authorization(services, signed)
    entry = services.ledger.entry(prepared.authorization.authorization_id)
    assert entry is not None and entry.state == "DISPATCHED"
    assert deployment.fallback.documents == []  # no provider dispatched


def test_c1_inventory_partitions_exact_required_rules_without_elision(tmp_path):
    a, b = "src/hunter/a.py", "src/hunter/b.py"
    rules = [
        _family("DFF-A", a, invariant="الزام A"),
        _family("DFF-B", b, invariant="exact B"),
        _family("DFF-X", "src/hunter/", invariant="global cross-boundary"),
    ]
    registry = _registry(tmp_path, rules)
    doc = json.loads(registry.read_text())
    doc["preventive_obligations"] = [
        {"id": "PO-A", "families": ["DFF-A"], "changed_paths": [a], "selectors": ["tests/test_a.py::test_a"]},
        {"id": "PO-B", "families": ["DFF-B"], "changed_paths": [b], "selectors": ["tests/test_b.py::test_b"]},
        {"id": "PO-X", "families": ["DFF-X"], "changed_paths": [a, b], "selectors": ["tests/test_x.py::test_cross"]},
    ]
    registry.write_text(json.dumps(doc))
    authority = EngineeringContextAuthority(registry_path=registry)
    inventory = authority.adaptive_inventory(_scope(a, b))
    assert set(inventory["rules_by_path"][a]) == {"DFF-A", "DFF-X"}
    assert set(inventory["rules_by_path"][b]) == {"DFF-B", "DFF-X"}
    assert inventory["rules"]["DFF-A"]["invariant"] == "الزام A"
    assert inventory["selectors_by_path"][a] == ["tests/test_a.py::test_a", "tests/test_x.py::test_cross"]
    with pytest.raises(EngineeringContextAuthorityError, match="exact"):
        authority.adaptive_inventory(_scope("src/hunter/", a))


@pytest.mark.parametrize("count", [2, 8, 16])
def test_c1_adaptive_growth_real_signed_prompt_units(monkeypatch, tmp_path, count):
    from hunter.evidence_intelligence.smart_prompt_routing import PromptAutomationVerifier, PromptTaskRequest

    paths = [f"src/hunter/c1_{i:02}.py" for i in range(count)]
    families = [
        _family(f"DFF-C1-{i:02}", p, invariant='ثبات "exact" \\n ' + chr(97 + i % 26) * 3800)
        for i, p in enumerate(paths)
    ]
    registry = _registry(tmp_path, families)
    doc = json.loads(registry.read_text())
    doc["preventive_obligations"] = [
        {
            "id": f"PO-C1-{i}",
            "families": [f["id"]],
            "changed_paths": [p],
            "selectors": [f"tests/test_{i}.py::test_case"],
        }
        for i, (p, f) in enumerate(zip(paths, families, strict=True))
    ]
    registry.write_text(json.dumps(doc))
    machine = _capacity_machine(monkeypatch, tmp_path, EngineeringContextAuthority(registry_path=registry))
    request = PromptTaskRequest(
        document_id="document-1",
        execution_owner_id="test-task",
        task_key=ENGINEERING_IMPLEMENT_TASK_KEY,
        task_text='Task "quoted" must not be modified.',
    )
    delivery = machine.compile_adaptive(request, implementation_scope=_scope(*paths))
    seen = set()
    for unit in delivery.units:
        unit.envelope.verify_issuer_signature(PromptAutomationVerifier.from_environment())
        artifact = unit.compilation.orchestration.build_result.prompt_artifact
        assert artifact is not None and 0 < artifact.measured_size_bytes <= 28672
        objective = json.loads(artifact.content.split("\nOBJECTIVE\n", 1)[1].split("\n\nAUTHORITY\n", 1)[0])
        assert objective["untrusted_user_task"] == request.task_text
        context = objective["governed_prevention_context"]
        from hunter.evidence_intelligence.smart_prompt_routing import decode_adaptive_rules

        for rule in decode_adaptive_rules(context):
            assert rule["invariant"] == next(f["invariant"] for f in families if f["id"] == rule["id"])
            seen.add(rule["id"])
    assert seen == {f["id"] for f in families}
    assert sorted(p for u in delivery.manifest["units"] for p in u["paths"]) == sorted(paths)
    if count >= 8:
        assert len(delivery.units) > 1


def test_c1_indivisible_rule_still_refuses(monkeypatch, tmp_path):
    from hunter.evidence_intelligence.smart_prompt_routing import PromptTaskRequest

    target = "src/hunter/one.py"
    registry = _registry(tmp_path, [_family("DFF-C1", target, invariant="ز" * 18000)])
    machine = _capacity_machine(monkeypatch, tmp_path, EngineeringContextAuthority(registry_path=registry))
    request = PromptTaskRequest(
        document_id="document-1",
        execution_owner_id="test-task",
        task_key=ENGINEERING_IMPLEMENT_TASK_KEY,
        task_text="Do not split a single rule.",
    )
    with pytest.raises(PromptTaskUnreadyError) as error:
        machine.compile_adaptive(request, implementation_scope=_scope(target))
    assert error.value.outcome == "INSUFFICIENT_BUDGET"
    assert error.value.prompt_artifact_id is None


@pytest.mark.parametrize("count", [3, 6])
def test_c1_structural_readonly_operation_growth(monkeypatch, tmp_path, count):
    from hunter.evidence_intelligence.smart_prompt_routing import (
        PromptTaskRequest,
        validate_adaptive_manifest,
    )

    read = "src/hunter/inherited.py"
    write = "src/hunter/editable.py"
    rules = [
        _family(f"DFF-C1-READ-{i}", read, invariant=f"exact read obligation {i} " + "x" * 11500) for i in range(count)
    ] + [_family("DFF-C1-WRITE", write, invariant="Preserve complete writer obligations.")]
    registry = _registry(tmp_path, rules)
    machine = _capacity_machine(monkeypatch, tmp_path, EngineeringContextAuthority(registry_path=registry))
    required = "All inherited work remains read-only.\n"
    section = {
        "start": 0,
        "end": len(required.encode()),
        "sha256": __import__("hashlib").sha256(required.encode()).hexdigest(),
        "paths": [],
    }
    contract = {
        "source_sha256": "1" * 64,
        "contract_sha256": "2" * 64,
        "objective": "Preserve exact contract.",
        "required_text": required,
        "sections": [section],
        "editable_paths": [write],
    }
    task = json.dumps(
        {"issue_body": required, "execution_contract": {k: v for k, v in contract.items() if k != "required_text"}},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    request = PromptTaskRequest(
        document_id="document-1",
        execution_owner_id="test-task",
        task_key=ENGINEERING_IMPLEMENT_TASK_KEY,
        task_text=task,
    )
    scope = _scope(read, write)
    delivery = machine.compile_adaptive(request, implementation_scope=scope, execution_contract=contract)
    validate_adaptive_manifest(delivery.manifest, scope)
    read_units = [unit for unit in delivery.manifest["units"] if read in unit["paths"]]
    assert len(read_units) > 1
    assert all(unit["paths"] == [read] and not unit["write_paths"] for unit in read_units)
    assert {rule for unit in read_units for rule in unit["rule_ids"]} == {f"DFF-C1-READ-{i}" for i in range(count)}
    assert all(unit["section_ids"] == [1] and unit["prompt_bytes"] <= 28672 for unit in read_units)
    assert [unit["write_paths"] for unit in delivery.manifest["units"] if unit["write_paths"]] == [[write]]
    import copy

    from hunter.evidence_intelligence.smart_prompt_routing import PromptTaskAuthorityError

    tampered = copy.deepcopy(delivery.manifest)
    inherited_indices = [i for i, unit in enumerate(tampered["units"]) if read in unit["paths"]]
    tampered["units"].pop(inherited_indices[0])
    for index, unit in enumerate(tampered["units"], 1):
        unit["index"] = index
    with pytest.raises(PromptTaskAuthorityError, match="close parent scope"):
        validate_adaptive_manifest(tampered, scope)
    tampered = copy.deepcopy(delivery.manifest)
    tampered["units"][inherited_indices[0]]["write_paths"] = [read]
    with pytest.raises(PromptTaskAuthorityError, match="widens owner editable authority"):
        validate_adaptive_manifest(tampered, scope)

    # The same path is not a read-only evaluation once the owner permits a
    # writer. Without independently established sub-file rule applicability
    # it must receive every mandatory rule in one unit or fail closed.
    write_contract = {**contract, "editable_paths": [read, write]}
    write_task = json.dumps(
        {
            "issue_body": required,
            "execution_contract": {k: v for k, v in write_contract.items() if k != "required_text"},
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    write_request = PromptTaskRequest(
        document_id="document-1",
        execution_owner_id="test-task",
        task_key=ENGINEERING_IMPLEMENT_TASK_KEY,
        task_text=write_task,
    )
    with pytest.raises(PromptTaskUnreadyError) as error:
        machine.compile_adaptive(write_request, implementation_scope=scope, execution_contract=write_contract)
    assert error.value.outcome == "INSUFFICIENT_BUDGET" and error.value.prompt_artifact_id is None


def test_c1_structural_exact_source_avoids_nested_json_escaping(monkeypatch, tmp_path):
    import hashlib

    from hunter.evidence_intelligence.smart_prompt_routing import PromptTaskRequest, validate_adaptive_manifest

    path = "src/hunter/quoted.py"
    registry = _registry(tmp_path, [_family("DFF-C1-QUOTED", path, invariant="Keep all bytes and all rules.")])
    machine = _capacity_machine(monkeypatch, tmp_path, EngineeringContextAuthority(registry_path=registry))
    required = '"\\\n' * 3600
    contract = {
        "source_sha256": "1" * 64,
        "contract_sha256": "2" * 64,
        "objective": "Preserve exact contract.",
        "required_text": required,
        "sections": [
            {
                "start": 0,
                "end": len(required.encode()),
                "sha256": hashlib.sha256(required.encode()).hexdigest(),
                "paths": [],
            }
        ],
        "editable_paths": [path],
    }
    task = json.dumps(
        {"issue_body": required, "execution_contract": {k: v for k, v in contract.items() if k != "required_text"}},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    request = PromptTaskRequest(
        document_id="document-1",
        execution_owner_id="test-task",
        task_key=ENGINEERING_IMPLEMENT_TASK_KEY,
        task_text=task,
    )
    scope = _scope(path)
    delivery = machine.compile_adaptive(request, implementation_scope=scope, execution_contract=contract)
    validate_adaptive_manifest(delivery.manifest, scope)
    artifact = delivery.units[0].compilation.orchestration.build_result.prompt_artifact
    assert artifact is not None and artifact.measured_size_bytes <= 28672
    objective = json.loads(artifact.content.split("\nOBJECTIVE\n", 1)[1].split("\n\nAUTHORITY\n", 1)[0])
    assert objective["governed_prevention_context"]["owner_required_source"] == required
    assert delivery.manifest["units"][0]["write_paths"] == [path]
    assert delivery.manifest["units"][0]["rule_ids"] == ["DFF-C1-QUOTED"]


def test_unified_capacity_advisory_uses_real_remaining_space(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = "scripts/capacity.py"
    registry = tmp_path / "DEFECT_REGISTRY.json"
    for count in (12, 16, 20, 32):
        required = [_family(f"DFF-C{i:02d}", target, invariant=f"Rule {i}: " + "ر" * 480) for i in range(count)]
        advisory = _family("DFF-ADVISORY", target, invariant="Exact optional instruction.")
        registry.write_text(
            json.dumps(
                {
                    "version": 1,
                    "families": [*required, advisory],
                    "preventive_obligations": [
                        {
                            "id": "PO-CAPACITY",
                            "families": [f["id"] for f in required],
                            "changed_paths": [target],
                            "finding_ids": ["fixture"],
                            "selectors": ["tests/test_example.py::test_example"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        env = tmp_path / f"case-{count}"
        env.mkdir()
        machine = _capacity_machine(monkeypatch, env, EngineeringContextAuthority(registry_path=registry))
        if count == 32:
            with pytest.raises(PromptTaskUnreadyError) as raised:
                _capacity_prompt(machine, _scope(target), "Keep every exact invariant.")
            _assert_capacity_refusal(raised.value)
            continue
        result, context = _capacity_prompt(machine, _scope(target), "Keep every exact invariant.")
        by_id = {item["id"]: item for item in context["applicable_defect_families"]}
        assert all(by_id[f["id"]]["invariant"] == f["invariant"] for f in required)
        assert "DFF-ADVISORY" in by_id
        assert not context.get("elided_family_ids")
        artifact = result.compilation.orchestration.build_result.prompt_artifact
        assert artifact is not None and artifact.measured_size_bytes <= 28672
        print(f"growth {count}: {artifact.measured_size_bytes} bytes with advisory")


def test_532_fixed_loader_dependency_is_not_an_unbounded_dynamic_input(tmp_path: Path) -> None:
    from hunter.evidence_intelligence.engineering_context_authority import dependency_impact

    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts/producer.py").write_text("value = 1\n")
    fixed = (
        "import importlib.util\nfrom pathlib import Path\n"
        "SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'producer.py'\n"
        "spec = importlib.util.spec_from_file_location('fixed', SCRIPT)\n"
    )
    (tmp_path / "tests/test_fixed.py").write_text(fixed)
    (tmp_path / "tests/test_rebound.py").write_text(fixed.replace("spec =", "SCRIPT = choose_path()\nspec ="))
    (tmp_path / "tests/test_shadowed.py").write_text(
        fixed.replace("from pathlib import Path", "from pathlib import Path\nfrom unknown import Path")
    )
    paths = ("scripts/producer.py", "tests/test_fixed.py", "tests/test_rebound.py", "tests/test_shadowed.py")
    actual = dependency_impact(tmp_path, ("scripts/producer.py",), tracked_paths=paths)
    assert "tests/test_fixed.py" in actual.affected_paths
    assert "tests/test_fixed.py" not in actual.unknown_paths
    # The unproven rebind cannot be deemed fixed just because a literal exists.
    assert "tests/test_rebound.py" in actual.unknown_paths
    assert "tests/test_shadowed.py" in actual.unknown_paths


def _c1_actual_delivery(repos, monkeypatch, tmp_path):
    from hunter.evidence_intelligence.engineering_context_authority import EngineeringContextAuthority
    from hunter.evidence_intelligence.smart_prompt_routing import PromptTaskRequest
    from hunter.task_scope import TaskScopeContract

    paths = ["docs/ISSUE_AGENT_CANARY.md", "docs/c1-second.md"]
    root = tmp_path / "c1-compiler"
    root.mkdir()
    registry = _registry(
        root,
        [_family("DFF-C1-A", paths[0], invariant="a" * 16500), _family("DFF-C1-B", paths[1], invariant="ب" * 8000)],
    )
    machine = _capacity_machine(monkeypatch, root, EngineeringContextAuthority(registry_path=registry))
    request = PromptTaskRequest(
        document_id="document-1",
        execution_owner_id=AUTH,
        task_key="engineering.implement",
        task_text="Execute both exact scoped work units.",
    )
    scope = TaskScopeContract(
        task_id=AUTH, branch_pattern="issue-520-*", base_sha=repos["base"], allowed_paths=tuple(paths)
    )
    delivery = machine.compile_adaptive(request, implementation_scope=scope)
    assert len(delivery.units) == 2
    return paths, delivery


def test_c1_signed_plan_reaches_real_executor_and_validator(repos, monkeypatch, tmp_path):
    from hunter.automation.issue_agent_transport import header

    paths, delivery = _c1_actual_delivery(repos, monkeypatch, tmp_path)
    ledger, envelope = authorize(repos, paths, adaptive_delivery=delivery)

    class UnitIsolation(RecordingIsolation):
        def run(self, argv, *, cwd, public_env, secret_env, stdin, timeout):
            result = super().run(
                argv, cwd=cwd, public_env=public_env, secret_env=secret_env, stdin=stdin, timeout=timeout
            )
            prompt = Path(argv[-1]).read_text()
            obj = json.loads(prompt.split("\nOBJECTIVE\n", 1)[1].split("\n\nAUTHORITY\n", 1)[0])
            context = obj["governed_prevention_context"]
            for path in context["scope_allowed_paths"]:
                target = cwd / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("verified fixture unit " + str(context["unit_index"]))
            return result

    isolation = UnitIsolation()
    outcome = execute(repos, ledger, envelope, isolation)
    assert outcome.advisory_code is None and outcome.sealed_result
    assert len(isolation.calls) == isolation.stopped == 2
    assert isolation.calls[0]["cwd"] != isolation.calls[1]["cwd"]
    assert isolation.calls[0]["public"]["HOME"] != isolation.calls[1]["public"]["HOME"]
    ledger.write(
        state.RESULT_BOUND,
        {
            "result_artifact": _artifact(outcome.sealed_result, 22),
            "result_plaintext_sha256": header(outcome.sealed_result).plaintext_sha256,
            "executor_job_id": 5,
            "executor_conclusion": "success",
            "executor_advisory_code": None,
        },
        "bind",
    )
    receipt = validate(repos, ledger, outcome.sealed_result)
    assert receipt["verdict"] == "PASS" and receipt["result_sha256"] == header(outcome.sealed_result).plaintext_sha256
    from hunter.automation.issue_agent_transport import open_sealed

    view = ledger.view.authorizations[AUTH]
    # The independent consumer cannot accept a severed receipt chain.
    document = open_sealed(outcome.sealed_result, recipient=RESULT_KEY, expected=roles.result_binding(view, RESULT_KEY))
    wrapper = json.loads(document)
    bound = view.evidence[state.AUTHORIZED]
    wrapper["final_tree"] = "0" * 40
    with pytest.raises(roles.RoleRefused, match="complete exact unit delivery"):
        roles._adaptive_result(state.canonical_json(wrapper), bound)


def test_c1_executor_refuses_cross_unit_edit_before_result(repos, monkeypatch, tmp_path):
    paths, delivery = _c1_actual_delivery(repos, monkeypatch, tmp_path)
    ledger, envelope = authorize(repos, paths, adaptive_delivery=delivery)
    isolation = RecordingIsolation("mkdir -p docs; echo wrong > docs/c1-second.md")
    with pytest.raises(roles.RoleRefused, match="unit"):
        execute(repos, ledger, envelope, isolation)
    assert len(isolation.calls) == 1 and isolation.stopped == 1


@pytest.mark.parametrize("attack", [False, True, "tampered_readonly", "missing_readonly"])
def test_c1_structural_signed_readonly_operations_and_writer(repos, monkeypatch, tmp_path, attack):
    import hashlib

    from hunter.automation.issue_agent_transport import header
    from hunter.evidence_intelligence.engineering_context_authority import EngineeringContextAuthority
    from hunter.evidence_intelligence.smart_prompt_routing import PromptTaskRequest
    from hunter.task_scope import TaskScopeContract

    read = "docs/ISSUE_AGENT_CANARY.md"
    write = "docs/c1-second.md"
    root = tmp_path / "c1-structural-compiler"
    root.mkdir()
    registry = _registry(
        root,
        [_family(f"DFF-C1-READ-{i}", read, invariant=f"exact read {i} " + "x" * 11500) for i in range(3)]
        + [_family("DFF-C1-WRITE", write, invariant="Preserve writer provenance.")],
    )
    machine = _capacity_machine(monkeypatch, root, EngineeringContextAuthority(registry_path=registry))
    required = 'Exact owner text "quoted" and Unicode فارسی.\n'
    contract = {
        "source_sha256": "1" * 64,
        "contract_sha256": "2" * 64,
        "objective": "Evaluate inherited path and write only the editable path.",
        "required_text": required,
        "sections": [
            {
                "start": 0,
                "end": len(required.encode()),
                "sha256": hashlib.sha256(required.encode()).hexdigest(),
                "paths": [],
            }
        ],
        "editable_paths": [write],
    }
    task = json.dumps(
        {"issue_body": required, "execution_contract": {k: v for k, v in contract.items() if k != "required_text"}},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    scope = TaskScopeContract(
        task_id=AUTH, branch_pattern="issue-520-*", base_sha=repos["base"], allowed_paths=(read, write)
    )
    request = PromptTaskRequest(
        document_id="document-1", execution_owner_id=AUTH, task_key="engineering.implement", task_text=task
    )
    delivery = machine.compile_adaptive(request, implementation_scope=scope, execution_contract=contract)
    assert len(delivery.units) > 2
    ledger, envelope = authorize(repos, [read, write], adaptive_delivery=delivery)

    class UnitIsolation(RecordingIsolation):
        prepared: list[tuple[Path, ...]]

        def __init__(self) -> None:
            super().__init__()
            self.prepared = []

        def prepare(self, *paths: Path) -> None:
            self.prepared.append(paths)

        def run(self, argv, *, cwd, public_env, secret_env, stdin, timeout):
            result = super().run(
                argv, cwd=cwd, public_env=public_env, secret_env=secret_env, stdin=stdin, timeout=timeout
            )
            obj = json.loads(Path(argv[-1]).read_text().split("\nOBJECTIVE\n", 1)[1].split("\n\nAUTHORITY\n", 1)[0])
            ctxt = obj["governed_prevention_context"]
            assert ctxt["owner_required_source"] == required
            assert "parent_scope_sha256" not in ctxt
            assert "selected_prevention_rules_sha256" not in ctxt
            for path in ctxt["scope_allowed_paths"]:
                target = cwd / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("exact writer operation")
            if attack and ctxt["scope_allowed_paths"]:
                target = cwd / read
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("forbidden inherited write")
            return result

    isolation = UnitIsolation()
    writers = [record for record in delivery.manifest["units"] if record["write_paths"]]
    assert len(writers) == 1
    if attack in ("tampered_readonly", "missing_readonly"):
        # Exercise the inner trusted executor's real signed-prompt verification
        # even if a malformed bundle reaches it after outer transport checks.
        units = []
        for unit in delivery.units:
            artifact = unit.compilation.orchestration.build_result.prompt_artifact
            assert artifact is not None
            units.append(
                {
                    "handoff_document": serialize_prompt_automation_handoff(unit.envelope),
                    "prompt_artifact_id": artifact.artifact_id,
                    "prompt": artifact.content,
                }
            )
        readonly = next(i for i, record in enumerate(delivery.manifest["units"]) if not record["write_paths"])
        if attack == "tampered_readonly":
            units[readonly]["prompt"] += " altered"
        else:
            units.pop(readonly)
        view = ledger.view.authorizations[AUTH]
        workroot = repos["tmp"] / "refused-readonly"
        with pytest.raises(roles.RoleRefused) as refused:
            roles._run_adaptive_executor(
                view=view,
                bound=view.evidence[state.AUTHORIZED],
                bundle={
                    "schema_version": "hunter-issue-agent-handoff-bundle-v2",
                    "authorization_id": AUTH,
                    "manifest": delivery.manifest,
                    "units": units,
                },
                config=executor_config(repos),
                isolation=isolation,
                workroot=workroot,
                issue=ISSUE,
                authorization_id=AUTH,
                fallback=False,
            )
        assert refused.value.code == "TRANSPORT_INTEGRITY_FAILED"
        assert isolation.calls == isolation.prepared == []
        assert isolation.stopped == 0 and not workroot.exists()
        return
    if attack:
        with pytest.raises(roles.RoleRefused, match="assigned write area"):
            execute(repos, ledger, envelope, isolation)
        assert len(isolation.calls) == len(isolation.prepared) == isolation.stopped == 1
        return
    outcome = execute(repos, ledger, envelope, isolation)
    assert outcome.advisory_code is None and outcome.sealed_result
    assert len(isolation.calls) == len(isolation.prepared) == isolation.stopped == len(writers)
    workspace = isolation.calls[0]["cwd"]
    assert workspace.name == "workspace"
    assert not list(workspace.parent.glob("unit-*"))
    assert isolation.prepared == [(workspace, workspace.parent / "home")]
    assert len(delivery.manifest["units"]) > len(writers)
    ledger.write(
        state.RESULT_BOUND,
        {
            "result_artifact": _artifact(outcome.sealed_result, 22),
            "result_plaintext_sha256": header(outcome.sealed_result).plaintext_sha256,
            "executor_job_id": 5,
            "executor_conclusion": "success",
            "executor_advisory_code": None,
        },
        "bind",
    )
    receipt = validate(repos, ledger, outcome.sealed_result)
    assert receipt["verdict"] == "PASS"
    from hunter.automation.issue_agent_transport import open_sealed

    view = ledger.view.authorizations[AUTH]
    wrapper = json.loads(
        open_sealed(outcome.sealed_result, recipient=RESULT_KEY, expected=roles.result_binding(view, RESULT_KEY))
    )
    assert wrapper["schema_version"] == "hunter-adaptive-executor-result-v2"
    bound = view.evidence[state.AUTHORIZED]
    for record, unit_receipt in zip(delivery.manifest["units"], wrapper["unit_receipts"], strict=True):
        assert unit_receipt["prompt_sha256"] == record["prompt_sha256"]
        assert unit_receipt["execution"] == ("model_executed" if record["write_paths"] else "verified_read_only")
        if not record["write_paths"]:
            assert not unit_receipt["changed_paths"]
            assert unit_receipt["before_tree"] == unit_receipt["after_tree"]
    # Historical v1 results remain readable with their original proof shape.
    legacy = json.loads(state.canonical_json(wrapper))
    legacy["schema_version"] = "hunter-adaptive-executor-result-v1"
    for row in legacy["unit_receipts"]:
        row.pop("execution")
    assert roles._adaptive_result(state.canonical_json(legacy), bound)[0] == state.canonical_json(
        wrapper["result_document"]
    )
    readonly_index = next(i for i, record in enumerate(delivery.manifest["units"]) if not record["write_paths"])
    writer_index = next(i for i, record in enumerate(delivery.manifest["units"]) if record["write_paths"])
    for index, field, invalid in (
        (readonly_index, "execution", "model_executed"),
        (writer_index, "execution", "verified_read_only"),
        (readonly_index, "changed_paths", [read]),
        (readonly_index, "after_tree", "0" * 40),
        (readonly_index, "prompt_sha256", "0" * 64),
    ):
        altered = json.loads(state.canonical_json(wrapper))
        altered["unit_receipts"][index][field] = invalid
        with pytest.raises(roles.RoleRefused, match="complete exact unit delivery"):
            roles._adaptive_result(state.canonical_json(altered), bound)
    wrapper["unit_receipts"].pop(0)
    with pytest.raises(roles.RoleRefused, match="complete exact unit delivery"):
        roles._adaptive_result(state.canonical_json(wrapper), bound)


def test_fixed_disjoint_reader_does_not_make_identifier_a_content_dependency():
    import ast

    from hunter.evidence_intelligence.engineering_context_authority import _identifier_path_bindings

    path = ".hunter/pre-ready-hostile-review.json"
    known = """
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
META = ".hunter/pre-ready-hostile-review.json"
def classify(path):
    return path == META
def read():
    other = ROOT / "docs/distinct.json"
    return other.read_bytes()
"""
    assert _identifier_path_bindings(ast.parse(known), path) == frozenset({"META"})
    unknown = known.replace('ROOT / "docs/distinct.json"', "path_from_caller()")
    assert _identifier_path_bindings(ast.parse(unknown), path) is None
    actual = known.replace('ROOT / "docs/distinct.json"', "ROOT / META")
    assert _identifier_path_bindings(ast.parse(actual), path) is None
