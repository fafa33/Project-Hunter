"""Exercise the actual collector and receipt verdict on authenticated adoption inputs."""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path("scripts").resolve()))
import hunter_collect_learning_observations as collector

from hunter.automation import issue_agent_knowledge as k

head = "0fec1933730a5715352b44261f4bbbeb742227f0"
old = "f38d5d9fe0a31feb2505d7c159a517077bd2d8d1"
base = "1d809e8dc7185b9dacb354eb8553f55f0dde5f92"
fixture = (
    "Confirmed and fixed in "
    + head
    + ". [family:DFF-063] [test:tests/test_governance_api_budget.py::test_candidate_admission_substitution_keeps_only_pr_numbers]"
)
valid = fixture.replace(
    ". [family:", ". Candidate stdout contains only PR numbers and diagnostics go to stderr. [family:"
)


class TestReceiptCases(unittest.TestCase):
    def collect(self, reply=None, who="fafa33", thread=False, target=4860258173):
        original = {
            "id": 4860258173,
            "user": {"login": "chatgpt-codex-connector"},
            "body": "Selector diagnostics contaminate stdout.",
            "path": "scripts/hunter_merge_readiness_v2.py",
            "original_line": 1214,
            "commit_id": old,
        }
        records = [original]
        if reply is not None:
            records.append({"id": 4861640143, "user": {"login": who}, "body": reply, "in_reply_to_id": target})
        with (
            patch.object(collector.governance, "request_json", side_effect=[records, []]),
            patch.dict(os.environ, {"GITHUB_EVENT_PATH": ""}),
        ):
            [entry] = collector.collect(
                "fafa33/Project-Hunter", "test", 821, head, base, thread_state={4860258173: thread}
            )
        return entry

    def verdict(self, entry):
        return k.receipt_verdict(
            k.KnowledgeView(repository_id=1), [entry], repository_id=1, trusted_reviewers=frozenset()
        )

    def test_actual_owner_disposition_missing_invariant_does_not_show_green(self):
        entry = self.collect(fixture)
        self.assertFalse(entry["receipt_eligible"])
        self.assertEqual(self.verdict(entry), ("failure", "1 owner disposition(s) incomplete for exact-head receipt"))

    def test_bystander_cannot_create_new_block(self):
        self.assertEqual(self.verdict(self.collect(fixture, who="external"))[0], "success")

    def test_legacy_without_disposition_stays_success(self):
        self.assertEqual(self.verdict(self.collect())[0], "success")

    def test_unrelated_thread_does_not_associate(self):
        self.assertEqual(self.verdict(self.collect(fixture, target=989898))[0], "success")

    def test_confirmed_valid_entry_still_fast_path_eligible(self):
        self.assertTrue(self.collect(valid)["receipt_eligible"])

    def test_old_head_never_shows_green_as_current_disposition(self):
        self.assertEqual(self.verdict(self.collect(valid.replace(head, old)))[0], "failure")

    def test_already_resolved_uses_unchanged_obligation_logic(self):
        entry = self.collect(fixture, thread=True)
        self.assertTrue(entry["obligation"])
        self.assertNotEqual(self.verdict(entry)[0], "success")

    def test_no_unsigned_receipt_or_family_is_created_for_bad_case(self):
        entry = self.collect(fixture)
        writes, _ = k.receipt_writes(
            k.KnowledgeView(repository_id=1),
            [entry],
            repository_id=1,
            trusted_reviewers=frozenset(),
            applicability=lambda *args: None,
            exact_head=head,
        )
        self.assertEqual(writes, [])

    def test_valid_familyless_owner_disposition_accepts_pending_adjudication(self):
        reply = valid.replace(" [family:DFF-063]", "")
        entry = self.collect(reply)
        self.assertTrue(entry["receipt_eligible"])
        view = k.KnowledgeView(repository_id=1)
        reviewers = frozenset({"chatgpt-codex-connector"})
        writes, refusals = k.receipt_writes(
            view,
            [entry],
            repository_id=1,
            trusted_reviewers=reviewers,
            applicability=lambda *args: None,
            exact_head=head,
        )
        self.assertEqual(refusals, [])
        self.assertEqual([w.kind for w in writes], ["knowledge_receipt"])
        self.assertEqual(writes[0].evidence["outcome"], "pending-adjudication")
        self.assertIsNone(writes[0].evidence["family_id"])
        self.assertEqual(k.receipt_verdict(view, [entry], repository_id=1, trusted_reviewers=reviewers)[0], "success")
        self.assertEqual(self.verdict(self.collect(reply.replace(head, old)))[0], "failure")

    def test_v2_reader_does_not_switch_legacy_collector_to_unicode_emission(self):
        # B2 is a Reader-only upgrade. The deployed v1 collector cannot grant a new receipt
        # merely because a future reader can decode complete UTF-8 evidence.
        reply = valid.replace(
            "Candidate stdout contains only PR numbers and diagnostics go to stderr.", "دانش کامل " * 220
        )
        entry = self.collect(reply)
        self.assertFalse(entry["receipt_eligible"])
        self.assertEqual(self.verdict(entry)[0], "failure")
        writes, _ = k.receipt_writes(
            k.KnowledgeView(repository_id=1),
            [entry],
            repository_id=1,
            trusted_reviewers=frozenset({"chatgpt-codex-connector"}),
            applicability=lambda *_: True,
            exact_head=head,
        )
        self.assertEqual(writes, [])


def test_scoped_collector_preserves_exact_authenticated_reply_bytes(monkeypatch):
    import hashlib

    from test_incremental_knowledge_learning import scoped_dff099_observation

    raw = scoped_dff099_observation()
    proof = raw["owner_adjudication"]
    original = {
        "id": proof["opening_comment_id"],
        "user": {"login": raw["reviewer"]},
        "body": raw["message"],
        "path": raw["path"],
        "original_line": 66,
        "commit_id": raw["source_event_head_sha"],
    }
    reply = {
        "id": proof["reply_comment_id"],
        "user": {"login": proof["owner_login"], "id": proof["owner_id"]},
        "body": proof["reply_body"],
        "in_reply_to_id": original["id"],
    }
    monkeypatch.setenv("GITHUB_EVENT_PATH", "")
    with patch.object(collector.governance, "request_json", side_effect=[[original, reply], []]):
        [entry] = collector.collect(
            proof["repository"],
            "fixture",
            proof["source_pr"],
            raw["reviewed_head_sha"],
            raw["reviewed_base_sha"],
            thread_state={original["id"]: True},
            preserve_owner_adjudication=True,
        )
    assert entry["owner_adjudication"] == proof
    assert entry["owner_adjudication"]["reply_sha256"] == hashlib.sha256(reply["body"].encode()).hexdigest()
    assert entry["receipt_eligible"] is True


def test_scoped_collector_conflicting_owner_replies_are_pending(monkeypatch):
    from test_incremental_knowledge_learning import scoped_dff099_observation

    raw = scoped_dff099_observation()
    proof = raw["owner_adjudication"]
    original = {
        "id": proof["opening_comment_id"],
        "user": {"login": raw["reviewer"]},
        "body": raw["message"],
        "path": raw["path"],
        "original_line": 66,
        "commit_id": raw["source_event_head_sha"],
    }
    reply = {
        "id": proof["reply_comment_id"],
        "user": {"login": proof["owner_login"], "id": proof["owner_id"]},
        "body": proof["reply_body"],
        "in_reply_to_id": original["id"],
    }
    conflicting = {
        **reply,
        "id": proof["reply_comment_id"] + 1,
        "body": reply["body"].replace("never substring-match", "always substring-match"),
    }
    monkeypatch.setenv("GITHUB_EVENT_PATH", "")
    with patch.object(collector.governance, "request_json", side_effect=[[original, reply, conflicting], []]):
        [entry] = collector.collect(
            proof["repository"],
            "fixture",
            proof["source_pr"],
            raw["reviewed_head_sha"],
            raw["reviewed_base_sha"],
            thread_state={original["id"]: True},
            preserve_owner_adjudication=True,
        )
    assert "owner_adjudication" in entry and entry["owner_adjudication"] is None
    assert not entry["receipt_eligible"] and entry["obligation"] is True
    assert entry["classification"] is None
    verdict = k.receipt_verdict(
        k.KnowledgeView(repository_id=1), [entry], repository_id=1, trusted_reviewers=frozenset()
    )
    assert verdict[0] == "failure"


def test_a2_scoped_profile_preserves_legacy_and_requires_exact_owner_id(monkeypatch):
    from test_incremental_knowledge_learning import scoped_dff099_observation

    raw = scoped_dff099_observation()
    proof = raw["owner_adjudication"]
    original = {
        "id": proof["opening_comment_id"],
        "user": {"login": raw["reviewer"]},
        "body": raw["message"],
        "path": raw["path"],
        "commit_id": raw["source_event_head_sha"],
    }
    reply = {
        "id": proof["reply_comment_id"],
        "user": {"login": proof["owner_login"], "id": proof["owner_id"]},
        "body": proof["reply_body"],
        "in_reply_to_id": original["id"],
    }
    monkeypatch.setenv("GITHUB_EVENT_PATH", "")

    def observe(families, owner):
        with patch.object(collector.governance, "request_json", side_effect=[[original, reply], []]):
            return collector.collect(
                proof["repository"],
                "fixture",
                proof["source_pr"],
                raw["reviewed_head_sha"],
                raw["reviewed_base_sha"],
                thread_state={original["id"]: False},
                preserve_owner_adjudication=True,
                scoped_families=families,
                expected_owner_id=owner,
            )[0]

    assert observe(frozenset({"DFF-099"}), proof["owner_id"])["owner_adjudication"] == proof
    rejected = observe(frozenset({"DFF-099"}), proof["owner_id"] + 1)
    assert rejected["owner_adjudication"] is None and rejected["adoption_input_incomplete"]
    legacy = observe(frozenset({"DFF-049"}), proof["owner_id"])
    assert "owner_adjudication" not in legacy and legacy["receipt_eligible"]
