from __future__ import annotations

import json
from pathlib import Path

import pytest

from hunter.evidence_intelligence.incremental_knowledge_learning import (
    LearningLedgerError,
    build_learning_ledger,
    historical_events,
)

REGISTRY = Path("docs/DEFECT_REGISTRY.json")
HEAD = "a" * 40
BASE = "b" * 40


def observation(**overrides):
    value = {
        "source": "github-review",
        "provider": "github-review",
        "event_id": "comment-1",
        "source_pr": 492,
        "reviewed_head_sha": HEAD,
        "reviewed_base_sha": BASE,
        "reviewer": "codex",
        "path": "src/hunter/example.py",
        "line": 12,
        "message": "A concrete finding",
        "availability": "available",
        "classification": None,
        "invariant": None,
        "affected_paths": [],
        "fix_reference": None,
        "regression_evidence": [],
        "claimed_family_id": None,
    }
    value.update(overrides)
    return value


def test_raw_reviewer_prose_never_invents_family_authority():
    ledger = build_learning_ledger(492, HEAD, BASE, [observation()], REGISTRY)
    assert ledger["items"][0]["state"] == "insufficient-evidence"
    assert ledger["items"][0]["proposal"] is None


def test_optional_provider_unavailability_is_nonblocking_observation():
    item = observation(
        source="sonar",
        provider="sonar",
        event_id="sonar-unavailable",
        availability="unavailable",
        message="provider unavailable",
    )
    ledger = build_learning_ledger(492, HEAD, BASE, [item], REGISTRY)
    assert ledger["items"][0]["state"] == "insufficient-evidence"
    assert ledger["source_availability"]["sonar"] == "unavailable"


def test_duplicate_delivery_collapses_deterministically():
    item = observation()
    assert build_learning_ledger(492, HEAD, BASE, [item, dict(item)], REGISTRY) == build_learning_ledger(
        492, HEAD, BASE, [dict(item)], REGISTRY
    )


def test_wrong_exact_head_fails_closed():
    with pytest.raises(LearningLedgerError, match="exact head"):
        build_learning_ledger(492, HEAD, BASE, [observation(reviewed_head_sha="c" * 40)], REGISTRY)


def test_complete_governed_event_enters_existing_family_pipeline():
    family = next(f for f in json.loads(REGISTRY.read_text())["families"] if f["id"] == "DFF-004")
    item = observation(
        classification="confirmed",
        invariant=family["invariant"],
        affected_paths=["src/hunter/example.py"],
        fix_reference="PR #492 commit deadbeef",
        regression_evidence=[family["regression_evidence"][0]],
        claimed_family_id="DFF-004",
    )
    ledger = build_learning_ledger(492, HEAD, BASE, [item], REGISTRY)
    assert ledger["items"][0]["state"] == "existing-family"
    assert ledger["items"][0]["proposal"]["canonical_family_id"] == "DFF-004"


def test_historical_backfill_translates_through_same_event_contract():
    events = historical_events(HEAD, BASE)
    confirmed = [e for e in events if e.get("classification") == "confirmed"]
    assert confirmed
    ledger = build_learning_ledger(confirmed[0]["source_pr"], HEAD, BASE, [confirmed[0]], REGISTRY)
    assert ledger["items"][0]["state"] == "existing-family"


def test_historical_nondefect_remains_excluded_observation():
    nondefect = next(e for e in historical_events(HEAD, BASE) if e.get("classification") != "confirmed")
    ledger = build_learning_ledger(nondefect["source_pr"], HEAD, BASE, [nondefect], REGISTRY)
    assert ledger["items"][0]["state"] == "excluded"


def test_reused_provider_event_identity_with_different_content_fails_closed():
    first = observation()
    second = observation(message="different evidence")
    with pytest.raises(LearningLedgerError, match="event identity"):
        build_learning_ledger(492, HEAD, BASE, [first, second], REGISTRY)


def test_ledger_rejects_non_hex_exact_head():
    with pytest.raises(LearningLedgerError, match="SHA"):
        build_learning_ledger(492, "z" * 40, BASE, [], REGISTRY)


def test_unavailable_confirmed_event_is_never_learned_as_defect():
    family = next(f for f in json.loads(REGISTRY.read_text())["families"] if f["id"] == "DFF-004")
    item = observation(
        availability="unavailable",
        classification="confirmed",
        invariant=family["invariant"],
        affected_paths=["src/hunter/example.py"],
        fix_reference="PR #493",
        regression_evidence=[family["regression_evidence"][0]],
        claimed_family_id="DFF-004",
    )
    ledger = build_learning_ledger(492, HEAD, BASE, [item], REGISTRY)
    assert ledger["items"][0]["state"] == "excluded"
    assert ledger["items"][0]["proposal"]["finding"]["classification"] == "provider-unavailable"


@pytest.mark.parametrize("classification", ["style", "obsolete", "infrastructure", "provider-unavailable"])
def test_supported_exclusion_classification_is_preserved(classification):
    item = observation(classification=classification)
    ledger = build_learning_ledger(492, HEAD, BASE, [item], REGISTRY)
    assert ledger["items"][0]["state"] == "excluded"
    assert ledger["items"][0]["proposal"]["finding"]["classification"] == classification


def test_unknown_classification_fails_closed():
    with pytest.raises(LearningLedgerError, match="classification"):
        build_learning_ledger(492, HEAD, BASE, [observation(classification="maybe-defect")], REGISTRY)


# Exact preserved observation from authenticated run 51853019801, artifact 17874164117.
ACTUAL_861 = {
    "adoption_input_incomplete": False,
    "affected_paths": [],
    "availability": "available",
    "claimed_family_id": None,
    "classification": None,
    "event_id": "review-comment-5057007273",
    "fix_reference": None,
    "invariant": None,
    "line": 66,
    "message": "## CodeQL / Incomplete URL substring sanitization\n\nThe string [publicnode.com](1) may be at an arbitrary position in the sanitized URL.\n\n[Show more details](https://github.com/fafa33/Project-Hunter/security/code-scanning/34)",
    "obligation": False,
    "path": "tests/test_sky_365day_scan.py",
    "provider": "github-review",
    "receipt_affected_path": None,
    "receipt_eligible": False,
    "receipt_family_id": None,
    "receipt_fix_reference": None,
    "receipt_invariant": None,
    "receipt_regression_evidence": [],
    "regression_evidence": [],
    "reviewed_base_sha": "f4152731fb4f90a5600dbaec2909cc800a1d9dd1",
    "reviewed_head_sha": "a8498f7c35eae602bdde366cc245dfd6235af33a",
    "reviewer": "github-advanced-security[bot]",
    "source": "github-review",
    "source_event_head_sha": "09c65fac382a9794b47d93cced53f400e3dfcc27",
    "source_pr": 861,
}


def test_actual_861_collector_consumer_contract(monkeypatch):
    import hashlib

    import hunter_collect_learning_observations as producer

    row = ACTUAL_861
    comment = {
        "id": 5057007273,
        "user": {"login": row["reviewer"]},
        "path": row["path"],
        "line": row["line"],
        "body": row["message"],
        "commit_id": row["source_event_head_sha"],
    }
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.setattr(
        producer.governance, "request_json", lambda repo, token, method, path: [comment] if "/comments?" in path else []
    )
    observations = producer.collect(
        "fafa33/Project-Hunter", "test-token", 861, row["reviewed_head_sha"], row["reviewed_base_sha"]
    )
    assert observations == [row]
    ledger = build_learning_ledger(861, row["reviewed_head_sha"], row["reviewed_base_sha"], observations, REGISTRY)
    item = ledger["items"][0]
    assert item["observation"] == row
    assert (
        item["observation_id"]
        == hashlib.sha256(
            json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
    )
    assert item["state"] == "insufficient-evidence" and item["proposal"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"receipt_eligible": True},
        {"obligation": 1},
        {"adoption_input_incomplete": "false"},
        {"receipt_regression_evidence": ["unverified"]},
        {"receipt_family_id": "DFF-099"},
        {"obligation": True, "adoption_input_incomplete": True},
        {"unexpected_field": False},
        {"reviewed_head_sha": "f" * 40},
    ],
)
def test_current_observation_rejects_malformed_receipt_metadata(changes):
    row = {**ACTUAL_861, **changes}
    with pytest.raises(LearningLedgerError):
        build_learning_ledger(861, ACTUAL_861["reviewed_head_sha"], ACTUAL_861["reviewed_base_sha"], [row], REGISTRY)


def test_current_observation_rejects_partial_profile():
    row = dict(ACTUAL_861)
    row.pop("adoption_input_incomplete")
    with pytest.raises(LearningLedgerError):
        build_learning_ledger(861, row["reviewed_head_sha"], row["reviewed_base_sha"], [row], REGISTRY)


@pytest.mark.parametrize("family", [None, "DFF-099"])
def test_receipt_metadata_alone_never_creates_learning_authority(family):
    row = {
        **ACTUAL_861,
        "receipt_eligible": True,
        "receipt_invariant": "A verified correction must preserve exact endpoint identity.",
        "receipt_fix_reference": ACTUAL_861["reviewed_head_sha"],
        "receipt_affected_path": ACTUAL_861["path"],
        "receipt_regression_evidence": [
            "tests/test_sky_365day_scan.py::test_disagreement_fixture_requires_exact_endpoint_identity"
        ],
        "receipt_family_id": family,
    }
    ledger = build_learning_ledger(861, row["reviewed_head_sha"], row["reviewed_base_sha"], [row], REGISTRY)
    assert ledger["items"][0]["observation"] == row
    assert ledger["items"][0]["state"] == "insufficient-evidence"
    assert ledger["items"][0]["proposal"] is None


def scoped_dff099_observation():
    """Exact historical identities, with public owner reply bytes; not a new production signature."""
    import hashlib

    head = "a8498f7c35eae602bdde366cc245dfd6235af33a"
    base = "f4152731fb4f90a5600dbaec2909cc800a1d9dd1"
    original = "09c65fac382a9794b47d93cced53f400e3dfcc27"
    path = "tests/test_sky_365day_scan.py"
    test = path + "::test_disagreement_fixture_requires_exact_endpoint_identity"
    invariant = "RPC disagreement fixtures must compare canonical endpoint identity exactly, never substring-match a lookalike hostname; production allowlist unchanged."
    body = f"Confirmed and fixed: {invariant} {head} [family:DFF-099] [test:{test}]"
    adjudication = {
        "schema_version": "hunter-owner-adjudication-v1",
        "repository": "fafa33/Project-Hunter",
        "source_pr": 861,
        "opening_comment_id": 5057007273,
        "reply_comment_id": 5061033157,
        "owner_login": "fafa33",
        "owner_id": 34549283,
        "reply_body": body,
        "reply_sha256": hashlib.sha256(body.encode()).hexdigest(),
        "reviewed_head_sha": head,
        "reviewed_base_sha": base,
        "source_event_head_sha": original,
        "affected_path": path,
        "correction_commit": head,
        "regression_evidence": [test],
        "family_id": "DFF-099",
        "invariant": invariant,
    }
    return observation(
        event_id="review-comment-5057007273",
        source_pr=861,
        reviewed_head_sha=head,
        reviewed_base_sha=base,
        source_event_head_sha=original,
        reviewer="chatgpt-codex-connector[bot]",
        path=path,
        classification="confirmed",
        invariant=invariant,
        affected_paths=[path],
        fix_reference=head,
        regression_evidence=[test],
        claimed_family_id="DFF-099",
        obligation=True,
        receipt_eligible=True,
        adoption_input_incomplete=False,
        receipt_invariant=invariant,
        receipt_fix_reference=head,
        receipt_affected_path=path,
        receipt_regression_evidence=[test],
        receipt_family_id="DFF-099",
        owner_adjudication=adjudication,
    )


def test_dff099_scoped_owner_clause_is_not_whole_family_equivalence():
    raw = scoped_dff099_observation()
    ledger = build_learning_ledger(861, raw["reviewed_head_sha"], raw["reviewed_base_sha"], [raw], REGISTRY)
    item = ledger["items"][0]
    assert item["state"] == "existing-family"
    finding = item["proposal"]["finding"]
    assert finding["owner_adjudication"] == raw["owner_adjudication"]
    assert finding["invariant"] == raw["invariant"]
    assert item["proposal"]["canonical_family_id"] == "DFF-099"
    assert item["proposal"]["canonical_write_authorized"] is False


@pytest.mark.parametrize("attack", ["raw-digest", "owner", "base", "reply-parent", "wrong-clause", "missing-profile"])
def test_scoped_dff099_owner_proof_rejects_conflict_or_stays_ambiguous(attack):
    import hashlib

    raw = scoped_dff099_observation()
    proof = raw["owner_adjudication"]
    if attack == "raw-digest":
        proof["reply_body"] += " modified"
    elif attack == "owner":
        proof["owner_login"] = "lookalike"
    elif attack == "base":
        proof["reviewed_base_sha"] = "0" * 40
    elif attack == "reply-parent":
        proof["opening_comment_id"] += 1
    elif attack == "missing-profile":
        raw["owner_adjudication"] = None
    else:
        text = proof["invariant"].replace("never substring-match", "always substring-match")
        proof["reply_body"] = proof["reply_body"].replace(proof["invariant"], text)
        proof["reply_sha256"] = hashlib.sha256(proof["reply_body"].encode()).hexdigest()
        proof["invariant"] = raw["invariant"] = raw["receipt_invariant"] = text
        ledger = build_learning_ledger(861, raw["reviewed_head_sha"], raw["reviewed_base_sha"], [raw], REGISTRY)
        assert ledger["items"][0]["state"] == "ambiguous"
        return
    with pytest.raises(LearningLedgerError):
        build_learning_ledger(861, raw["reviewed_head_sha"], raw["reviewed_base_sha"], [raw], REGISTRY)
