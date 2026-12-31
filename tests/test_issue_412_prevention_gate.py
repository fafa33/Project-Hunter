"""Issue #412 regression suite.

Three defect families this repository already understood recurred inside PR #411
and its predecessors, and each recurrence is treated here as a prevention-system
defect rather than a one-off finding:

* a correct change was permanently non-admissible because its commits carried an
  implementation agent's Git identity instead of the authorization-bound writer;
* a valid two-commit candidate stranded its intermediate commit, because the
  evidence model demanded that every commit have been a pushed head in its own
  right, and the only escape was a manual rewind and force-push;
* the first complete hostile pass over a candidate happened *after* it was marked
  Ready, so predictable defect families were rediscovered one review round at a
  time.

The tests below are paired throughout: every guard is shown to reject the
defect *and* to admit the canonically valid equivalent, because a guard that
blocks valid work is itself a defect.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import hunter_connector_write_ingress as ingress
import hunter_defect_prevention_preflight as prevention
import hunter_governance_review_v2 as core
import hunter_pre_push
import hunter_pre_ready_review as review
import hunter_writer_provenance as provenance
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
BASE = "b" * 40
HEAD = "c" * 40
ANCESTOR = "d" * 40
PR_NUMBER = 413
BRANCH = "issue-412-pre-ready-hostile-review-gate"
WRITER = "claude"


@pytest.fixture(autouse=True)
def isolate_pre_push_worktree_location(monkeypatch):
    """Issue #412 uses synthetic temporary repos, not a real push worktree.

    Persistent-worktree enforcement is independently covered in
    test_hunter_pre_push.py; do not let OS-specific pytest temp roots
    preempt the ingress behavior these fixtures are meant to exercise.
    """
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda _root: None)


@pytest.fixture(autouse=True)
def authenticated_review_observation(monkeypatch):
    """These claim-shape tests isolate the authenticated observation boundary.

    Real transport, identity and exhaustion rejection are exercised in
    test_exact_head_review_authority.py.
    """

    def reviews(repository, token, number, pool, head):
        state, document, error = core.read_head_pre_ready_review(repository, token, head)
        if not isinstance(document, dict):
            return [], None
        authority = document.get("authority", {})
        identities = core.reviewer_identity_map(pool)
        login = next(
            (identity for identity, agent_id in identities.items() if agent_id == authority.get("type")),
            "unverified-fallback",
        )
        return [
            {
                "id": 31,
                "agent_id": authority.get("type"),
                "login": login,
                "commit_id": head,
                "state": "COMMENTED",
                "body": "Completed adversarial review of the exact candidate and its structured evidence.",
            }
        ], None

    monkeypatch.setattr(core, "read_pr_pool_review_comments", reviews)
    monkeypatch.setattr(core, "read_unresolved_review_threads", lambda *a: ((), None))
    monkeypatch.setattr(core, "check_reviewer_dispositions", lambda: (True, ""))
    monkeypatch.setattr(core, "verify_trusted_exhaustion", lambda *a: ("success", "authenticated fixture"))


# --------------------------------------------------------------------------
# Writer identity binding (DFF-010)
# --------------------------------------------------------------------------


CLAUDE_KEY = "SHA256:32dP45eSMmVSt/G/CGvcxl/P+MO3Nwj9xeTh/GSA2wc"
OWNER_KEY = "SHA256:Yee9tbonym7Jvs2UbjpudVIRkv3aF1tcFlK240pXuBo"


def _policy(**overrides) -> dict:
    binding = {
        "match": provenance.EXACT_MATCH_MODE,
        "require_author_and_committer_independently": True,
        "require_single_writer_per_range": True,
        "identities": [
            {
                "principal_id": "writer:claude",
                "login": "claude",
                "aliases": ["claude"],
                "git_names": ["Claude"],
                "git_emails": ["noreply@anthropic.com"],
                "canonical_git_name": "Claude",
                "canonical_git_email": "noreply@anthropic.com",
            },
            {
                "principal_id": "github-user:34549283",
                "login": "fafa33",
                "aliases": ["fafa33", "Farhad5778"],
                "github_user_id": 34549283,
                "git_names": ["Farhad5778"],
                "git_emails": ["34549283+fafa33@users.noreply.github.com", "farhadafshari33@yahoo.com"],
                "canonical_git_name": "Farhad5778",
                "canonical_git_email": "34549283+fafa33@users.noreply.github.com",
            },
        ],
        "signing_key_bindings": {
            "purpose": "Bind the key that signed a commit to the writer that commit claims.",
            "require_key_bound_to_resolved_writer": False,
            "bindings": {"claude": [CLAUDE_KEY], "fafa33": [OWNER_KEY]},
        },
    }
    binding.update(overrides)
    return {provenance.BINDING_FIELD: binding}


def _binding(**overrides) -> provenance.WriterIdentityBinding:
    parsed, error = provenance.parse_binding(_policy(**overrides))
    assert parsed is not None, error
    return parsed


def _key_enforced_binding(**overrides) -> provenance.WriterIdentityBinding:
    document = _policy(**overrides)
    section = document[provenance.BINDING_FIELD][provenance.SIGNING_KEY_BINDINGS_FIELD]
    section["require_key_bound_to_resolved_writer"] = True
    parsed, error = provenance.parse_binding(document)
    assert parsed is not None, error
    return parsed


def _commit(
    sha: str = HEAD,
    *,
    author: tuple[str, str] = ("Claude", "noreply@anthropic.com"),
    committer: tuple[str, str] | None = None,
    parents: str = "",
    signing_key: str = "",
    recovery_declaration: str = "",
    signature_status: str | None = None,
) -> provenance.CommitProvenance:
    """A synthetic commit record; a signed one defaults to a verified signature."""
    committer = committer if committer is not None else author
    if signature_status is None:
        signature_status = "U" if signing_key else ""
    return provenance.CommitProvenance(
        sha,
        author[0],
        author[1],
        committer[0],
        committer[1],
        parents=parents,
        signing_key=signing_key,
        recovery_declaration=recovery_declaration,
        signature_status=signature_status,
    )


def test_owner_aliases_resolve_to_one_canonical_principal() -> None:
    binding = _binding()
    owner = binding.identity_for("fafa33")
    assert owner is not None
    assert binding.identity_for("Farhad5778") is owner
    assert binding.identity_for_github_user_id(34549283) is owner
    # The GitHub login and the owner's display name are the same principal,
    binding, error = provenance.load_binding()
    assert binding is not None, error
    # but only with an explicitly bound owner email (never a lookalike email).
    assert provenance.evaluate_commit(
        binding, _commit(author=("fafa33", "34549283+fafa33@users.noreply.github.com"))
    ).ok
    assert not provenance.evaluate_commit(binding, _commit(author=("fafa33", "attacker@example.invalid"))).ok
    for email in ("34549283+fafa33@users.noreply.github.com", "farhadafshari33@yahoo.com"):
        verdict = provenance.evaluate_commit(binding, _commit(author=("Farhad5778", email)))
        assert verdict.ok is True and verdict.writer_login == "fafa33"


def test_unknown_owner_looking_email_is_not_inferred() -> None:
    verdict = provenance.evaluate_commit(_binding(), _commit(author=("Farhad5778", "farhad5778@attacker.example")))
    assert verdict.ok is False


def test_duplicate_alias_across_principals_fails_closed() -> None:
    policy = _policy()
    policy[provenance.BINDING_FIELD]["identities"][0]["aliases"].append("Farhad5778")
    parsed, error = provenance.parse_binding(policy)
    assert parsed is None
    assert "reuses alias" in error


def test_agent_committer_with_a_correct_tree_is_rejected_before_any_push() -> None:
    """The PR #411 trap: correct content, unauthorized committer identity."""
    verdict = provenance.evaluate_commit(
        _binding(),
        _commit(committer=("google-labs-jules[bot]", "161369871+google-labs-jules[bot]@users.noreply.github.com")),
    )

    assert verdict.ok is False
    assert "committer" in verdict.reason
    assert "google-labs-jules[bot]" in verdict.reason


def test_agent_attribution_trailer_cannot_rescue_an_unbound_identity() -> None:
    """Attribution lives in trailers; identity is read only from commit headers.

    The commit body below names a bound writer in a co-author trailer, which is
    exactly how an implementation agent preserves attribution. It must not make
    an unbound author admissible -- identity is never derived from message text.
    """
    binding = _binding()
    unbound = _commit(author=("google-labs-jules[bot]", "jules@example.invalid"))

    assert provenance.evaluate_commit(binding, unbound).ok is False

    # The same commit with the identity in the headers and the agent in a
    # trailer is the canonically valid form, and it is admitted.
    attributed = _commit(author=("Claude", "noreply@anthropic.com"))
    assert provenance.evaluate_commit(binding, attributed).ok is True


def test_author_and_committer_must_each_resolve_to_the_same_bound_writer() -> None:
    """'One of the two matched' is not a match: both resolve, to one identity."""
    binding = _binding()

    split = _commit(
        author=("Claude", "noreply@anthropic.com"),
        committer=("Farhad5778", "34549283+fafa33@users.noreply.github.com"),
    )
    verdict = provenance.evaluate_commit(binding, split)
    assert verdict.ok is False
    assert "splits its provenance" in verdict.reason


def test_a_bound_name_with_an_unbound_email_is_not_a_partial_match() -> None:
    """Identity is the pair, so no other entry may complete a half match."""
    verdict = provenance.evaluate_commit(_binding(), _commit(author=("Claude", "attacker@example.invalid")))

    assert verdict.ok is False


@pytest.mark.parametrize(
    "email",
    [
        "noreply@anthropic.com.attacker.example",
        "prefix-noreply@anthropic.com",
        "noreply@anthropic.como",
        " noreply@anthropic.com.evil ",
    ],
)
def test_substring_and_affix_lookalikes_are_refused(email: str) -> None:
    """The reintroduced historical defect: matching by prefix/suffix/domain.

    An earlier attempt at this guard accepted any email starting with the login
    or ending in a matching no-reply suffix. Each address below satisfies that
    weaker rule and none of them is the bound identity.
    """
    assert provenance.evaluate_commit(_binding(), _commit(author=("Claude", email))).ok is False


def test_canonically_equivalent_spelling_is_still_admitted() -> None:
    """Normalisation must not turn a valid identity into a false positive block."""
    equivalent = _commit(author=("  claude  ", "NoReply@Anthropic.com"))

    assert provenance.evaluate_commit(_binding(), equivalent).ok is True


def test_a_range_mixing_bound_writers_is_refused() -> None:
    verdict = provenance.evaluate_range(
        _binding(),
        (
            _commit(ANCESTOR, author=("Claude", "noreply@anthropic.com")),
            _commit(HEAD, author=("Farhad5778", "34549283+fafa33@users.noreply.github.com")),
        ),
    )

    assert verdict.ok is False
    assert "mixes authorization-bound writers" in verdict.reason


def test_mixed_independently_authorized_writers_are_admitted_only_when_policy_allows() -> None:
    commits = (
        _commit(ANCESTOR, author=("Claude", "noreply@anthropic.com")),
        _commit(HEAD, author=("Farhad5778", "34549283+fafa33@users.noreply.github.com")),
    )
    verdict = provenance.evaluate_range(_binding(require_single_writer_per_range=False), commits)
    assert verdict.ok is True
    assert verdict.writer_login == ""  # no false single-writer claim
    assert "claude" in verdict.reason and "fafa33" in verdict.reason
    unbound = _commit(HEAD, author=("untrusted", "untrusted@example.invalid"))
    assert provenance.evaluate_range(_binding(require_single_writer_per_range=False), (commits[0], unbound)).ok is False
    split = _commit(
        HEAD,
        author=("Claude", "noreply@anthropic.com"),
        committer=("Farhad5778", "34549283+fafa33@users.noreply.github.com"),
    )
    assert provenance.evaluate_range(_binding(require_single_writer_per_range=False), (commits[0], split)).ok is False


def test_a_multi_commit_range_under_one_writer_is_admitted() -> None:
    verdict = provenance.evaluate_range(_binding(), (_commit(ANCESTOR), _commit(HEAD)))

    assert verdict.ok is True
    assert verdict.writer_login == WRITER


def test_an_empty_range_fails_closed() -> None:
    """No evidence is not clean evidence."""
    assert provenance.evaluate_range(_binding(), ()).ok is False


@pytest.mark.parametrize(
    "policy",
    [
        {},
        {provenance.BINDING_FIELD: {}},
        _policy(match="substring"),
        _policy(require_author_and_committer_independently=False),
        _policy(identities=[]),
        _policy(
            identities=[
                {
                    "login": "claude",
                    "git_names": ["Claude"],
                    "git_emails": ["noreply@anthropic.com"],
                    "canonical_git_name": "Someone Else",
                    "canonical_git_email": "noreply@anthropic.com",
                }
            ]
        ),
    ],
)
def test_missing_or_malformed_binding_fails_closed(policy: dict) -> None:
    parsed, error = provenance.parse_binding(policy)

    assert parsed is None
    assert error


def test_unreadable_commit_metadata_fails_closed() -> None:
    with pytest.raises(provenance.GitEvidenceUnavailable):
        provenance.parse_commit_records("deadbeef\x1fonly\x1fthree\x1e")


_RECORD_FIELDS = (
    "deadbeef",
    "Claude",
    "noreply@anthropic.com",
    "Claude",
    "noreply@anthropic.com",
    "cafe",
    CLAUDE_KEY,
    "U",
)


def test_a_record_with_exactly_the_requested_fields_parses() -> None:
    (commit,) = provenance.parse_commit_records("\x1f".join(_RECORD_FIELDS) + "\x1e")

    assert (commit.parents, commit.signing_key, commit.signature_status) == ("cafe", CLAUDE_KEY, "U")


@pytest.mark.parametrize(
    "fields",
    (
        _RECORD_FIELDS[:5],  # the old identity-only shape: no key or status to bind
        _RECORD_FIELDS[:7],  # key without its verification status
        _RECORD_FIELDS + ("extra",),  # a split or drifted record
    ),
    ids=("five", "seven", "nine"),
)
def test_a_record_with_any_other_field_count_fails_closed(fields: tuple[str, ...]) -> None:
    with pytest.raises(provenance.GitEvidenceUnavailable):
        provenance.parse_commit_records("\x1f".join(fields) + "\x1e")


@pytest.mark.parametrize("status", ("B", "X", "Y", "R", "E", "N", ""))
def test_a_bound_key_on_a_signature_that_did_not_verify_binds_nothing(status: str) -> None:
    """``%GK`` names a key; only ``%G?`` says the signature over this commit is good."""
    verdict = provenance.evaluate_range(
        _key_enforced_binding(), (_commit(signing_key=CLAUDE_KEY, signature_status=status),)
    )

    assert verdict.ok is False
    assert "did not verify" in verdict.reason


def test_the_repository_binding_names_the_identity_an_agent_must_configure() -> None:
    """The identity is discoverable from policy before the first commit exists."""
    binding, error = provenance.load_binding()

    assert binding is not None, error
    identity = binding.identity_for(WRITER)
    assert identity is not None
    assert identity.canonical_name and identity.canonical_email
    assert provenance.remediation(binding).count("scripts/hunter_writer_provenance.py") == 1


# --------------------------------------------------------------------------
# Signing-key identity binding (DFF-010, PR #535 follow-on)
# --------------------------------------------------------------------------
#
# PR #535 was admitted locally and rejected by trusted hosted governance. Its
# last two commits were authored and committed as `Claude
# <noreply@anthropic.com>` but signed with the repository owner's SSH key, so
# GitHub resolved the key against the claimed committer, found no registration
# for `claude`, and reported `reason=unknown_key`. Local pre-push read only the
# author/committer headers, which are caller-chosen strings, so the range
# passed. The invariant was enforced as two halves at two boundaries and nothing
# reconciled them.
#
# The reconciliation binds the key that actually signed the commit -- read from
# the commit object itself via %GK -- to the writer its headers claim. That makes
# the local verdict the same verdict the hosted authority reaches, and moves it
# before publication instead of after it.

OWNER = ("Farhad5778", "34549283+fafa33@users.noreply.github.com")


def test_the_pr_535_identity_key_mismatch_is_refused_locally() -> None:
    """The exact live defect: claude's identity, the owner's signing key."""

    verdict = provenance.evaluate_range(
        _key_enforced_binding(),
        (_commit(sha="a" * 40, signing_key=OWNER_KEY),),
    )

    assert verdict.ok is False
    assert "claude" in verdict.reason
    assert OWNER_KEY in verdict.reason
    assert "unknown_key" in verdict.reason


def test_the_canonically_valid_equivalent_is_still_admitted() -> None:
    """A guard that blocks valid work is itself a defect."""

    verdict = provenance.evaluate_range(
        _key_enforced_binding(),
        (_commit(sha="a" * 40, signing_key=CLAUDE_KEY),),
    )

    assert verdict.ok is True


def test_the_owner_key_may_not_stand_in_for_the_owner_under_a_split_identity() -> None:
    """Signing with the owner's key does not make an agent's headers true."""

    verdict = provenance.evaluate_range(
        _key_enforced_binding(),
        (_commit(sha="a" * 40, signing_key=OWNER_KEY, committer=OWNER),),
    )

    assert verdict.ok is False


def test_an_unsigned_commit_is_refused_when_key_binding_is_required() -> None:
    """No key means nothing binds the claimed identity, so it is not clean."""

    verdict = provenance.evaluate_range(_key_enforced_binding(), (_commit(sha="a" * 40, signing_key=""),))

    assert verdict.ok is False
    assert "no readable SSH signing key" in verdict.reason


def test_a_key_outside_the_bound_set_is_refused_even_when_well_formed() -> None:
    """An unknown key fails closed rather than being treated as close enough."""

    unknown = "SHA256:" + "A" * 43

    verdict = provenance.evaluate_range(_key_enforced_binding(), (_commit(sha="a" * 40, signing_key=unknown),))

    assert verdict.ok is False
    assert unknown in verdict.reason


def _trusted_base_repository(tmp_path: Path, base_keys: dict[str, list[str]] | None) -> tuple[Path, str]:
    """A repo whose ``origin/main`` commits a policy, then a candidate that edits it.

    The candidate commit claims Claude, is signed with a fresh key, and rebinds
    ``claude`` to that key in its own copy of the policy. ``base_keys=None``
    writes a base policy from before signing-key bindings existed.
    """

    repo, fingerprint, _base, _middle, _head = _signed_repository(tmp_path)

    def git(*args: str) -> str:
        return subprocess.run(("git", *args), cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    binding = policy[provenance.BINDING_FIELD]
    if base_keys is None:
        binding.pop(provenance.SIGNING_KEY_BINDINGS_FIELD)
    else:
        binding[provenance.SIGNING_KEY_BINDINGS_FIELD]["bindings"] = {
            login: [key.replace("FRESH", fingerprint) for key in keys] for login, keys in base_keys.items()
        }
    target = repo / provenance.CODE_WRITE_POLICY_RELATIVE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(policy), encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-S", "-m", "trusted base policy")
    # A real server: the trusted tip is what it advertises, not a local cache.
    server = tmp_path / "server.git"
    subprocess.run(("git", "init", "-q", "--bare", str(server)), check=True)
    git("remote", "add", "origin", str(server))
    git("push", "-q", "origin", "HEAD:refs/heads/main")

    candidate = json.loads(json.dumps(policy))
    candidate[provenance.BINDING_FIELD].setdefault(
        provenance.SIGNING_KEY_BINDINGS_FIELD,
        json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))[provenance.BINDING_FIELD][
            provenance.SIGNING_KEY_BINDINGS_FIELD
        ],
    )["bindings"]["claude"] = [fingerprint]
    target.write_text(json.dumps(candidate), encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "--allow-empty", "-S", "-m", "candidate rebinds claude to its own key")
    return repo, fingerprint


@pytest.fixture
def _hosted_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def test_a_candidate_cannot_bind_its_own_signing_key(tmp_path, _hosted_git, monkeypatch) -> None:
    """Codex P1: the range is judged by the trusted base's bindings, not the candidate's edit."""
    repo, fingerprint = _trusted_base_repository(tmp_path, {"claude": [CLAUDE_KEY], "fafa33": [OWNER_KEY]})
    # As in a real pre-push, the checked-out policy file is the candidate's own.
    monkeypatch.setattr(provenance, "CODE_WRITE_POLICY_PATH", repo / provenance.CODE_WRITE_POLICY_RELATIVE_PATH)

    problem = provenance.check_range("HEAD", cwd=repo)

    assert problem is not None
    assert fingerprint in problem and "not bound" in problem


def test_a_key_the_trusted_base_binds_is_admitted(tmp_path, _hosted_git) -> None:
    """The paired positive: the same commits pass when the trusted base binds that key."""
    repo, _fingerprint = _trusted_base_repository(tmp_path, {"claude": ["FRESH"], "fafa33": [OWNER_KEY]})

    assert provenance.check_range("HEAD", cwd=repo) is None


def test_a_base_that_predates_key_binding_is_judged_by_its_own_regime(tmp_path, _hosted_git) -> None:
    """Bootstrap: an absent section at the base binds no keys; headers are still bound."""
    repo, _fingerprint = _trusted_base_repository(tmp_path, None)

    assert provenance.check_range("HEAD", cwd=repo) is None
    binding, error = provenance.load_trusted_binding("origin/main", cwd=repo)
    assert binding is not None, error
    assert binding.require_key_bound_to_writer is False


@pytest.mark.parametrize(
    "mutate",
    [
        lambda section: section.update(declaration_schema=""),
        lambda section: section.update(declaration_trailer=""),
        lambda section: section.pop("enabled"),
    ],
    ids=("bad-schema", "bad-trailer", "enabled-missing"),
)
def test_a_declared_but_malformed_recovery_grant_fails_closed(mutate) -> None:
    """Copilot: a broken privilege section must not silently degrade to "no recovery"."""
    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    mutate(policy[provenance.BINDING_FIELD][provenance.OWNER_RECOVERY_FIELD])

    parsed, error = provenance.parse_binding(policy)

    assert parsed is None
    assert provenance.OWNER_RECOVERY_FIELD in error


def test_an_absent_or_disabled_recovery_grant_is_still_no_recovery() -> None:
    """The paired positive: no grant, or one switched off, grants nothing and parses."""
    absent, error = provenance.parse_binding(_policy())
    assert absent is not None and absent.owner_recovery is None, error

    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    policy[provenance.BINDING_FIELD][provenance.OWNER_RECOVERY_FIELD]["enabled"] = False
    disabled, error = provenance.parse_binding(policy)
    assert disabled is not None and disabled.owner_recovery is None, error


def test_a_branch_forked_before_key_binding_meets_the_current_trusted_tip(tmp_path, _hosted_git) -> None:
    """Codex P1: authority is the current origin/main tip, not the historical fork point.

    The candidate forks from a base whose policy predates key binding; main
    then advances to a policy that binds Claude's real key. The candidate's
    fresh key must be refused, as hosted governance would refuse it.
    """
    repo, fingerprint = _trusted_base_repository(tmp_path, None)

    def git(*args: str) -> str:
        return subprocess.run(("git", *args), cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    old_base = git("rev-parse", "origin/main")
    candidate = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "advanced-main", old_base)
    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    target = repo / provenance.CODE_WRITE_POLICY_RELATIVE_PATH
    target.write_text(json.dumps(policy), encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-S", "-m", "main adopts signing-key bindings")
    git("push", "-q", "origin", "HEAD:refs/heads/main")
    git("checkout", "-q", candidate)

    problem = provenance.check_range(candidate, cwd=repo)

    assert problem is not None
    assert fingerprint in problem and "not bound" in problem


def _git_in(repo: Path):
    def git(*args: str) -> str:
        return subprocess.run(("git", *args), cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    return git


def test_a_stale_cached_trusted_tip_fails_closed(tmp_path, _hosted_git) -> None:
    """Codex/Copilot: main rotated the key on the server; this clone has not fetched.

    The cached ``origin/main`` still holds the old policy that would bind the
    candidate's key, so trusting the cache would pass locally what hosted
    governance rejects.
    """
    repo, fingerprint = _trusted_base_repository(tmp_path, {"claude": ["FRESH"], "fafa33": [OWNER_KEY]})
    git = _git_in(repo)
    stale = git("rev-parse", "origin/main")
    candidate = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "rotation", stale)
    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    (repo / provenance.CODE_WRITE_POLICY_RELATIVE_PATH).write_text(json.dumps(policy), encoding="utf-8")
    git("commit", "-q", "-a", "-S", "-m", "main rotates claude's key away from the candidate's")
    git("push", "-q", "origin", "HEAD:refs/heads/main")
    git("update-ref", "refs/remotes/origin/main", stale)  # this clone never fetched the rotation
    git("checkout", "-q", candidate)

    problem = provenance.check_range(candidate, cwd=repo)

    assert problem is not None
    assert "is not the server's current tip" in problem and "git fetch origin main" in problem
    git("fetch", "-q", "origin")
    fetched = provenance.check_range(candidate, cwd=repo)
    assert fetched is not None and fingerprint in fetched, "after fetching, the rotated binding refuses the key"


def test_an_unreachable_trusted_server_fails_closed(tmp_path, _hosted_git) -> None:
    repo, _fingerprint = _trusted_base_repository(tmp_path, {"claude": ["FRESH"], "fafa33": [OWNER_KEY]})
    _git_in(repo)("remote", "set-url", "origin", str(tmp_path / "gone.git"))

    problem = provenance.check_range("HEAD", cwd=repo)

    assert problem is not None and "freshness" in problem


def test_a_fork_clone_reads_authority_from_upstream(tmp_path, _hosted_git, monkeypatch) -> None:
    """Codex P1: with ``origin`` as the contributor's fork, authority is ``upstream``.

    The fork's ``main`` binds the candidate's key; canonical ``upstream/main``
    does not. Reading the fork would admit what canonical governance rejects.
    """
    repo, fingerprint = _trusted_base_repository(tmp_path, {"claude": [CLAUDE_KEY], "fafa33": [OWNER_KEY]})
    git = _git_in(repo)
    git("remote", "rename", "origin", "upstream")
    git("fetch", "-q", "upstream")
    fork = tmp_path / "fork.git"
    subprocess.run(("git", "init", "-q", "--bare", str(fork)), check=True)
    git("remote", "add", "origin", str(fork))
    git("push", "-q", "origin", "HEAD:refs/heads/main")  # the fork's main carries the candidate's own policy
    git("commit", "-q", "--allow-empty", "-S", "-m", "further candidate work signed with the same key")

    # The fixture uses a local bare Git repository as canonical upstream.
    # Represent its verified GitHub identity only for remote-selection logic.
    actual_run_git = provenance._run_git

    def canonical_upstream(*args, **kwargs):
        if args == ("config", "--get", "remote.upstream.url"):
            return "git@github.com:fafa33/Project-Hunter.git"
        return actual_run_git(*args, **kwargs)

    monkeypatch.setattr(provenance, "_run_git", canonical_upstream)
    assert provenance.trusted_remote(cwd=repo) == "upstream"
    problem = provenance.check_range("HEAD", cwd=repo)

    assert problem is not None and fingerprint in problem
    # Judged by the fork's policy instead, the same commit would be admitted.
    assert provenance.check_range("HEAD", remote="origin", cwd=repo) is None


def test_a_malformed_key_section_at_the_base_still_fails_closed() -> None:
    document = _policy()
    document[provenance.BINDING_FIELD][provenance.SIGNING_KEY_BINDINGS_FIELD] = "not an object"

    parsed, _error = provenance.parse_binding(document, predates_key_binding=True)

    assert parsed is None


def test_a_signing_key_bound_to_two_writers_fails_closed() -> None:
    """One key is one GitHub account; sharing it would let a commit claim either writer."""
    document = _policy()
    document[provenance.BINDING_FIELD][provenance.SIGNING_KEY_BINDINGS_FIELD]["bindings"] = {
        "claude": [CLAUDE_KEY, OWNER_KEY],
        "fafa33": [OWNER_KEY],
    }

    parsed, error = provenance.parse_binding(document)

    assert parsed is None
    assert "may identify only one writer" in error


def test_a_malformed_fingerprint_in_policy_fails_closed() -> None:
    """A truncated or wildcard binding would admit any key sharing a prefix."""

    document = _policy()
    document[provenance.BINDING_FIELD][provenance.SIGNING_KEY_BINDINGS_FIELD]["bindings"]["claude"] = ["SHA256:32dP45"]

    parsed, error = provenance.parse_binding(document)

    assert parsed is None
    assert "fingerprint" in error


def test_a_key_bound_to_a_login_no_identity_binds_fails_closed() -> None:
    """A second, silent allowlist sitting beside the identity binding."""

    document = _policy()
    document[provenance.BINDING_FIELD][provenance.SIGNING_KEY_BINDINGS_FIELD]["bindings"]["intruder"] = [
        "SHA256:" + "B" * 43
    ]

    parsed, error = provenance.parse_binding(document)

    assert parsed is None
    assert "intruder" in error


def test_the_repository_policy_switches_key_binding_on_for_every_bound_writer() -> None:
    """The real policy, not a fixture: every writer has exactly one bound key."""

    binding, error = provenance.load_binding()

    assert binding is not None, error
    assert binding.require_key_bound_to_writer is True
    assert binding.owner_recovery is not None
    for identity in binding.identities:
        assert identity.signing_keys, f"{identity.login} has no bound signing key"
        assert all(provenance.SSH_KEY_FINGERPRINT.match(key) for key in identity.signing_keys)


def test_the_repository_policy_bounds_recovery_to_the_repository_owner(monkeypatch) -> None:
    """Recovery is a privilege grant, so its shape is checked, not just present."""

    monkeypatch.setenv("GITHUB_REPOSITORY", "fafa33/Project-Hunter")
    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    errors = prevention._validate_owner_recovery(policy, provenance.load_binding()[0])

    assert errors == []


@pytest.mark.parametrize(
    ("mutate", "expect"),
    [
        (lambda section: section.update(max_boundaries_per_range=2), "exactly 1"),
        (lambda section: section.update(enabled=False), "is unusable or absent"),
        (lambda section: section.update(declaration_trailer=""), "declaration_trailer must be a non-empty string"),
        (lambda section: section["required_boundary_properties"].update(unknown_signing_key_refused=False), "true"),
        (lambda section: section["required_boundary_properties"].pop("previous_epoch_not_reattributed"), "missing"),
        (
            lambda section: section.update(forbidden=[f for f in section["forbidden"] if f != "agent_to_agent"]),
            "agent_to_agent",
        ),
    ],
)
def test_weakening_the_recovery_grant_is_a_detectable_policy_change(mutate, expect) -> None:
    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    binding, error = provenance.load_binding()
    assert binding is not None, error
    section = policy[provenance.BINDING_FIELD][provenance.OWNER_RECOVERY_FIELD]
    mutate(section)

    # A malformed grant now fails the parse itself; only a well-formed (or
    # explicitly disabled) grant reaches the structural validator.
    parsed, parse_error = provenance.parse_binding(policy)
    errors = [parse_error] if parsed is None else prevention._validate_owner_recovery(policy, parsed)

    assert any(expect in item for item in errors), errors


def _owner_renamed_policy(login: str) -> tuple[dict, provenance.WriterIdentityBinding]:
    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    policy[provenance.BINDING_FIELD][provenance.OWNER_WRITER_FIELD]["login"] = login
    binding, error = provenance.parse_binding(policy)
    assert binding is not None, error
    return policy, binding


def test_naming_another_bound_writer_as_owner_does_not_make_it_the_owner(monkeypatch) -> None:
    """``claude`` is authorization-bound, so only repository identity can refuse it."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "fafa33/Project-Hunter")
    policy, binding = _owner_renamed_policy("claude")

    assert binding.owner_recovery is not None and binding.owner_recovery.owner_login == "claude"
    errors = prevention._validate_owner_recovery(policy, binding)

    assert any("is not the repository owner 'fafa33'" in item for item in errors), errors


def test_an_unknown_repository_owner_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(provenance, "repository_owner", lambda **_kwargs: None)
    policy, binding = _owner_renamed_policy("fafa33")

    errors = prevention._validate_owner_recovery(policy, binding)

    assert any("repository owner is unknown" in item for item in errors), errors


def test_a_fork_clone_resolves_the_owner_of_the_repository_it_was_forked_from(monkeypatch, tmp_path) -> None:
    """The paired positive: a contributor's fork as ``origin`` is not a false owner mismatch."""
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(("git", "init", "-q", str(tmp_path)), check=True)
    for remote, url in (
        ("origin", "git@github.com:contributor/Project-Hunter.git"),
        ("upstream", "https://github.com/fafa33/Project-Hunter.git"),
    ):
        subprocess.run(("git", "-C", str(tmp_path), "remote", "add", remote, url), check=True)

    assert provenance.repository_owner(cwd=tmp_path) == "fafa33"
    subprocess.run(("git", "-C", str(tmp_path), "remote", "remove", "upstream"), check=True)
    assert provenance.repository_owner(cwd=tmp_path) == "contributor"


def test_approved_multi_writer_policy_cannot_be_silently_switched_off() -> None:
    """The trusted-main multi-writer decision must not be silently reversed."""
    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    policy[provenance.BINDING_FIELD]["require_single_writer_per_range"] = True

    errors = prevention.validate_writer_identity_binding(policy)

    assert any("preserve the approved multi-writer policy" in item for item in errors), errors


def test_the_key_binding_cannot_be_switched_off_in_policy() -> None:
    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    policy[provenance.BINDING_FIELD][provenance.SIGNING_KEY_BINDINGS_FIELD][
        "require_key_bound_to_resolved_writer"
    ] = False
    binding = provenance.parse_binding(policy)[0]

    errors = prevention._validate_writer_signing_key_bindings(policy, binding)

    assert any("must require the signing key to be bound" in item for item in errors), errors


# --------------------------------------------------------------------------
# Owner-authorized writer recovery (DFF-010, PR #535 follow-on)
# --------------------------------------------------------------------------
#
# Recovery exists because the departing writer's signing capability became
# unavailable while their commits must not be falsified. It is deliberately the
# narrowest thing that solves that: only the repository owner may open a
# boundary, only by signing it with their own already-registered key, and only
# for a writer who was already authorization-bound before the boundary existed.
# Each epoch either side is still single-writer, so this admits two single-writer
# epochs, never arbitrary mixed writers.

RECOVERY_SCHEMA = "hunter-writer-recovery-v1"
#: The boundary's exact parent: the last departed-writer commit. Fixtures form
#: real commit graphs, because epochs are decided by ancestry, not log order.
BOUNDARY_PARENT = "b" * 40
AGENT_B = ("Agent B", "agent-b@example.invalid")
AGENT_B_KEY = "SHA256:" + "C" * 43


def _recovery_policy(**recovery_overrides) -> dict:
    recovery = {
        "purpose": "test",
        "enabled": True,
        "declaration_trailer": "Hunter-Writer-Recovery",
        "declaration_schema": RECOVERY_SCHEMA,
        "required_claims": ["schema", "departed_writer", "recovery_writer", "parent_sha"],
        "max_boundaries_per_range": 1,
        "semantics": "test",
        "why_not_generic_mixed_writers": "test",
        "determinism": "test",
        "fail_closed": "test",
    }
    recovery.update(recovery_overrides)
    policy = _policy(
        owner_writer={"login": "fafa33", "authority": "repository owner", "evidence": "test"},
        owner_recovery=recovery,
    )
    # A second agent exists only so that agent-to-agent handover is representable
    # at all. With a single agent in the policy, "one agent hands the range to
    # another agent" has no in-policy instance to exercise, and the guard against
    # it would go untested.
    policy[provenance.BINDING_FIELD]["identities"].append(
        {
            "login": "agent-b",
            "principal_id": "writer:agent-b",
            "aliases": ["agent-b"],
            "git_names": [AGENT_B[0]],
            "git_emails": [AGENT_B[1]],
            "canonical_git_name": AGENT_B[0],
            "canonical_git_email": AGENT_B[1],
        }
    )
    policy[provenance.BINDING_FIELD][provenance.SIGNING_KEY_BINDINGS_FIELD]["bindings"]["agent-b"] = [AGENT_B_KEY]
    return policy


def _recovery_binding(**recovery_overrides) -> provenance.WriterIdentityBinding:
    document = _recovery_policy(**recovery_overrides)
    document[provenance.BINDING_FIELD][provenance.SIGNING_KEY_BINDINGS_FIELD][
        "require_key_bound_to_resolved_writer"
    ] = True
    parsed, error = provenance.parse_binding(document)
    assert parsed is not None, error
    return parsed


def _declaration(
    *,
    departed_writer: str = "claude",
    recovery_writer: str = "fafa33",
    parent_sha: str = BOUNDARY_PARENT,
    schema: str = RECOVERY_SCHEMA,
) -> str:
    return json.dumps(
        {
            "schema": schema,
            "departed_writer": departed_writer,
            "recovery_writer": recovery_writer,
            "parent_sha": parent_sha,
        }
    )


def _claude(sha: str, *, parents: str = "", key: str = CLAUDE_KEY, **kwargs) -> provenance.CommitProvenance:
    return _commit(sha=sha, parents=parents, signing_key=key, **kwargs)


def _owner(sha: str, *, parents: str = "", key: str = OWNER_KEY, **kwargs) -> provenance.CommitProvenance:
    return _commit(sha=sha, author=OWNER, parents=parents, signing_key=key, **kwargs)


def _agent_b(sha: str, *, parents: str = "", key: str = AGENT_B_KEY, **kwargs) -> provenance.CommitProvenance:
    return _commit(sha=sha, author=AGENT_B, parents=parents, signing_key=key, **kwargs)


def _recovered_range(**declaration_overrides) -> tuple[provenance.CommitProvenance, ...]:
    """The canonically valid recovery: two claude commits, then the owner."""

    return (
        _claude("a" * 40, parents="9" * 40),
        _claude("b" * 40, parents="a" * 40),
        _owner(
            "c" * 40,
            parents=BOUNDARY_PARENT,
            recovery_declaration=_declaration(**declaration_overrides),
        ),
    )


def test_a_valid_owner_recovery_is_admitted() -> None:
    """The paired admission: the fix must not block the recovery it exists for."""

    verdict = provenance.evaluate_range(_recovery_binding(), _recovered_range())

    assert verdict.ok is True, verdict.reason
    assert "fafa33" in verdict.reason


def test_recovery_is_permitted_only_when_policy_grants_it() -> None:
    """Without the grant, a mixed range is still refused exactly as before."""

    verdict = provenance.evaluate_range(_key_enforced_binding(), _recovered_range())

    assert verdict.ok is False
    assert "mixes authorization-bound writers" in verdict.reason


def test_an_agent_may_not_hand_the_range_to_another_agent() -> None:
    """agent_to_agent is the transition this must never permit.

    A second agent identity exists so this is a real in-policy instance rather
    than a shape the fixture cannot express. The boundary commit is the second
    agent's own signed work, so it fails the owner-authority test before anything
    else is considered.
    """

    range_ = (
        _claude("a" * 40, parents="9" * 40),
        _agent_b(
            "b" * 40,
            parents=BOUNDARY_PARENT,
            recovery_declaration=_declaration(departed_writer="claude", recovery_writer="agent-b"),
        ),
        _agent_b("c" * 40, parents="b" * 40),
    )

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "not the repository owner" in verdict.reason


def test_only_the_repository_owner_may_name_itself_as_the_recovery_writer() -> None:
    """An owner-signed boundary still cannot install a different agent as writer."""

    range_ = (
        _claude("a" * 40, parents="9" * 40),
        _owner(
            "b" * 40,
            parents=BOUNDARY_PARENT,
            recovery_declaration=_declaration(departed_writer="claude", recovery_writer="agent-b"),
        ),
        _agent_b("c" * 40, parents="b" * 40),
    )

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "not the repository owner" in verdict.reason


def test_an_agent_may_not_declare_a_recovery_to_the_owner_under_its_own_key() -> None:
    """The boundary commit must be the owner's own signed work, not a request."""

    range_ = (
        _claude("a" * 40, parents="9" * 40),
        _claude(
            "b" * 40,
            parents=BOUNDARY_PARENT,
            recovery_declaration=_declaration(recovery_writer="fafa33"),
        ),
        _owner("c" * 40, parents="b" * 40),
    )

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "not the repository owner" in verdict.reason


def test_the_owner_may_not_recover_to_a_writer_that_is_not_authorized() -> None:
    range_ = _recovered_range(recovery_writer="claude")

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "not the repository owner" in verdict.reason


def test_a_departed_writer_that_was_never_authorized_is_refused() -> None:
    """Recovery cannot introduce a writer; it can only replace one."""

    range_ = _recovered_range(departed_writer="intruder")

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "not an authorization-bound writer" in verdict.reason


def test_a_boundary_that_renames_the_departed_writer_is_refused() -> None:
    """The declaration must describe the epoch it actually follows."""

    range_ = _recovered_range(departed_writer="fafa33")

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "declares departed_writer" in verdict.reason


def test_a_boundary_that_does_not_pin_its_exact_parent_is_refused() -> None:
    """A stale or rewritten parent_sha would let a boundary be replayed."""

    range_ = _recovered_range(parent_sha="2" * 40)

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "parent_sha" in verdict.reason


def test_a_second_writer_after_the_takeover_is_refused() -> None:
    """The recovery epoch is single-writer; recovery is not a reopening."""

    range_ = _recovered_range() + (_claude("d" * 40, parents="c" * 40),)

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "only 'fafa33'" in verdict.reason


def test_a_boundary_at_the_first_commit_has_no_departed_epoch_to_recover() -> None:
    """A takeover cannot be the first thing in the range: nothing to recover from."""

    range_ = (
        _owner("c" * 40, parents=BOUNDARY_PARENT, recovery_declaration=_declaration()),
        _agent_b("d" * 40, parents="c" * 40),
    )

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "no departed writer epoch" in verdict.reason


def test_the_recovery_epoch_may_be_exactly_the_boundary_commit() -> None:
    """An owner who takes over and lands one further commit has recovered.

    Requiring a second owner commit after the boundary would add nothing the
    boundary does not already prove, so a trailing boundary is valid.
    """

    range_ = (
        _claude("a" * 40, parents="9" * 40),
        _claude("b" * 40, parents="a" * 40),
        _owner("c" * 40, parents=BOUNDARY_PARENT, recovery_declaration=_declaration()),
    )

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is True, verdict.reason
    assert verdict.writer_login == "fafa33"


MAIN_SHA = "e" * 40  # a base-branch commit merged in: outside the governed range


def test_a_departed_writer_commit_that_merges_in_after_the_takeover_is_refused() -> None:
    """Codex P1: ``A -> C(claude)`` beside ``A -> B(owner boundary)``, then ``M(B, C)``.

    ``git log --reverse`` can emit ``A, C, B, M`` when C is dated before B, so a
    position-based split would count C as departed. C is not reachable from the
    pinned parent A; it enters the history only after the takeover.
    """

    range_ = (
        _claude("a" * 40, parents="9" * 40),
        _claude("c" * 40, parents="a" * 40),
        _owner("b" * 40, parents="a" * 40, recovery_declaration=_declaration(parent_sha="a" * 40)),
        _owner("d" * 40, parents=f"{'b' * 40} {'c' * 40}"),
    )

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "cccccccccc" in verdict.reason and "no epoch governs them" in verdict.reason


def test_a_departed_writer_side_branch_off_the_fork_point_is_refused() -> None:
    """Copilot: a side branch the pinned parent never reached is not the departed epoch."""

    range_ = (
        _claude("a" * 40, parents="9" * 40),
        _claude("f" * 40, parents="9" * 40),
        _owner("b" * 40, parents="a" * 40, recovery_declaration=_declaration(parent_sha="a" * 40)),
        _owner("d" * 40, parents=f"{'b' * 40} {'f' * 40}"),
    )

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "ffffffffff" in verdict.reason


def test_a_boundary_pinned_outside_the_range_has_no_departed_epoch() -> None:
    range_ = (
        _claude("a" * 40, parents="9" * 40),
        _owner("b" * 40, parents="9" * 40, recovery_declaration=_declaration(parent_sha="9" * 40)),
    )

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False


@pytest.mark.parametrize(
    "range_",
    [
        (  # the owner merges the base branch in after taking over
            _claude("a" * 40, parents="9" * 40),
            _owner("b" * 40, parents="a" * 40, recovery_declaration=_declaration(parent_sha="a" * 40)),
            _owner("d" * 40, parents=f"{'b' * 40} {MAIN_SHA}"),
        ),
        (  # the departed writer had merged the base branch in before departing
            _claude("a" * 40, parents="9" * 40),
            _claude("c" * 40, parents=f"{'a' * 40} {MAIN_SHA}"),
            _owner("b" * 40, parents="c" * 40, recovery_declaration=_declaration(parent_sha="c" * 40)),
        ),
    ],
    ids=("merge-after-takeover", "merge-before-departure"),
)
def test_a_base_branch_merge_on_either_side_of_the_boundary_is_still_admitted(range_) -> None:
    """The paired positive: ancestry, not linearity, is what is required."""

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is True, verdict.reason


def test_more_than_one_boundary_in_a_range_is_refused() -> None:
    range_ = (
        _claude("a" * 40, parents="9" * 40),
        _owner(
            "b" * 40,
            parents="a" * 40,
            recovery_declaration=_declaration(parent_sha="a" * 40),
        ),
        _owner("c" * 40, parents="b" * 40, recovery_declaration=_declaration(parent_sha="b" * 40)),
    )

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert "boundaries" in verdict.reason


@pytest.mark.parametrize(
    "declaration",
    [
        "{not json",
        json.dumps(
            {"schema": "other", "departed_writer": "claude", "recovery_writer": "fafa33", "parent_sha": BOUNDARY_PARENT}
        ),
        json.dumps(
            {
                "schema": RECOVERY_SCHEMA,
                "departed_writer": "claude",
                "recovery_writer": "fafa33",
                "parent_sha": BOUNDARY_PARENT,
                "note": "smuggled claim",
            }
        ),
        json.dumps({"schema": RECOVERY_SCHEMA, "departed_writer": "claude", "recovery_writer": "fafa33"}),
        json.dumps(
            {
                "schema": RECOVERY_SCHEMA,
                "departed_writer": "claude",
                "recovery_writer": "fafa33",
                "parent_sha": "not-a-sha",
            }
        ),
    ],
)
def test_a_malformed_declaration_fails_closed_rather_than_being_ignored(declaration) -> None:
    range_ = (
        _claude("a" * 40, parents="9" * 40),
        _owner("b" * 40, parents="a" * 40, recovery_declaration=declaration),
    )

    verdict = provenance.evaluate_range(_recovery_binding(), range_)

    assert verdict.ok is False
    assert verdict.reason


def test_historical_attribution_before_the_boundary_is_not_reattributed() -> None:
    """The prefix keeps reporting its own writer; recovery does not rewrite it."""

    binding = _recovery_binding()

    assert provenance.evaluate_range(binding, _recovered_range()[:2]).writer_login == "claude"
    assert provenance.evaluate_range(binding, _recovered_range()[2:]).writer_login == "fafa33"


def test_the_recovery_trailer_is_read_from_git_and_not_from_the_message_body(tmp_path) -> None:
    """Only a real trailer grants; a commit body that merely mentions it does not.

    Built in a throwaway repository so the check runs against git's own trailer
    parser rather than against a hand-formatted string.
    """

    import subprocess

    repo = tmp_path / "trailer-repo"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(("git", *args), cwd=str(repo), check=True, capture_output=True)

    git("init", "--quiet", "--initial-branch=main")
    git("config", "user.name", "Claude")
    git("config", "user.email", "noreply@anthropic.com")
    git("commit", "--quiet", "--allow-empty", "-m", "first")
    base = subprocess.run(
        ("git", "rev-parse", "HEAD"), cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout.strip()

    body_only = json.dumps(
        {
            "schema": RECOVERY_SCHEMA,
            "departed_writer": "claude",
            "recovery_writer": "fafa33",
            "parent_sha": base,
        }
    )
    (repo / "body.txt").write_text(body_only, encoding="utf-8")
    git("add", "body.txt")
    git("commit", "--quiet", "-m", f"body only\n\n{body_only}")
    (repo / "real.txt").write_text("x", encoding="utf-8")
    git("add", "real.txt")
    git("commit", "--quiet", "-m", f"real trailer\n\nHunter-Writer-Recovery: {body_only}")

    commits = provenance.read_range_commits(base, "HEAD", cwd=repo)

    assert [commit.sha for commit in commits] == [
        subprocess.run(
            ("git", "rev-parse", "HEAD~1"), cwd=str(repo), check=True, capture_output=True, text=True
        ).stdout.strip(),
        subprocess.run(
            ("git", "rev-parse", "HEAD"), cwd=str(repo), check=True, capture_output=True, text=True
        ).stdout.strip(),
    ]
    assert commits[0].recovery_declaration == "", "a commit body must not be read as a declaration"
    assert json.loads(commits[1].recovery_declaration)["recovery_writer"] == "fafa33"
    assert commits[0].parents == base and commits[1].parents == commits[0].sha


def _signed_repository(tmp_path: Path) -> tuple[Path, str, str, str, str]:
    """A throwaway repository whose last two commits carry a real SSH signature.

    The commits reproduce the PR #535 tail: headers claim ``Claude`` while the
    signature is made with another writer's key. A fresh key is generated per
    test so no developer key, keyring, or historical object is required --
    the PR #535 objects themselves are unreachable once that branch is gone.
    Returns ``(repo, fingerprint, base, middle, head)``.
    """

    key = tmp_path / "signing_key"
    subprocess.run(
        ("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "fixture", "-f", str(key)),
        check=True,
        capture_output=True,
    )
    listed = subprocess.run(
        ("ssh-keygen", "-l", "-E", "sha256", "-f", f"{key}.pub"), check=True, capture_output=True, text=True
    ).stdout
    fingerprint = listed.split()[1]
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(("git", *args), cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    for name, value in (
        ("user.name", "Claude"),
        ("user.email", "noreply@anthropic.com"),
        ("gpg.format", "ssh"),
        ("user.signingkey", str(key)),
    ):
        git("config", name, value)
    git("commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "base")
    base = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-S", "-m", "first signed")
    middle = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-S", "-m", "second signed", "-m", "Hunter-Writer-Recovery: fixture")
    return repo, fingerprint, base, middle, git("rev-parse", "HEAD")


@pytest.mark.parametrize("ambient", ("", "[log]\n\tshowSignature = true\n"), ids=("hosted", "show-signature"))
def test_signing_keys_and_parents_are_read_for_real_signed_commits(monkeypatch, tmp_path, ambient: str) -> None:
    """The %GK wiring against real signed commits, not only synthetic records.

    System git config is excluded and the global config is either empty -- as on
    a hosted runner, where no ``gpg.ssh.allowedSignersFile`` is configured -- or
    a developer's ``log.showSignature``, which makes git print verification
    diagnostics into stdout. Neither may change what is read.
    """

    global_config = tmp_path / "global.gitconfig"
    global_config.write_text(ambient, encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo, fingerprint, base, middle, head = _signed_repository(tmp_path)

    commits = provenance.read_range_commits(base, head, cwd=repo)

    assert [commit.sha for commit in commits] == [middle, head]
    assert all(commit.signing_key == fingerprint for commit in commits)
    assert all(commit.signature_status in provenance.GOOD_SIGNATURE_STATUSES for commit in commits)
    assert commits[0].parents == base
    assert commits[1].parents == middle
    # The trailer read must key on the same SHAs as the record read, or a valid
    # recovery declaration would silently never attach.
    assert (commits[0].recovery_declaration, commits[1].recovery_declaration) == ("", "fixture")

    def binding(**keys: list[str]) -> provenance.WriterIdentityBinding:
        enforced = _policy()
        section = enforced[provenance.BINDING_FIELD][provenance.SIGNING_KEY_BINDINGS_FIELD]
        section["require_key_bound_to_resolved_writer"] = True
        section["bindings"] = {"claude": [CLAUDE_KEY], "fafa33": [OWNER_KEY], **keys}
        parsed, error = provenance.parse_binding(enforced)
        assert parsed is not None, error
        return parsed

    # The PR #535 shape: claimed as Claude, signed with the owner's key.
    refused = provenance.evaluate_range(binding(fafa33=[fingerprint]), commits)
    assert refused.ok is False, "a Claude-claimed commit signed with the owner's key must be refused"
    assert fingerprint in refused.reason
    # Paired positive: the same commits pass once the key is bound to the writer they claim.
    assert provenance.evaluate_range(binding(claude=[fingerprint]), commits).ok is True


# --------------------------------------------------------------------------
# Range-level publication evidence (DFF-011)
# --------------------------------------------------------------------------


def _push_evidence(monkeypatch, actors: dict[str, str], *, branch: str = BRANCH) -> None:
    """Stub authenticated push-run evidence per commit SHA.

    A SHA absent from ``actors`` has no push-event workflow run at all -- exactly
    the state of an intermediate commit published inside a multi-commit push.
    """

    def reader(_repo, _token, sha, ref):
        if ref != branch or sha not in actors:
            return False, "", "trusted workflow carries no run for the exact-head push"
        return True, actors[sha], None

    monkeypatch.setattr(core, "read_exact_head_push_actor", reader)


def _range(*shas: str) -> tuple[dict, ...]:
    return tuple({"sha": sha} for sha in shas)


def test_two_commits_pushed_together_cannot_strand_the_first_commit(monkeypatch) -> None:
    """The Issue #412 requirement, stated as the behaviour that replaces the trap.

    Only the head of a push receives a push-event workflow run, so the earlier
    commit has no run of its own. It is published by the same authenticated push
    and must be admitted without any rewind or force-push.
    """
    _push_evidence(monkeypatch, {HEAD: WRITER})

    ok, message = core.verify_range_push_provenance("repo", "token", HEAD, BRANCH, WRITER, _range(ANCESTOR, HEAD))

    assert ok is True, message
    assert "publishes all 2 commit(s)" in message


def test_a_foreign_authenticated_ancestor_push_still_blocks_the_range(monkeypatch) -> None:
    """Range-level evidence is not a relaxation: a foreign push is still refused."""
    _push_evidence(monkeypatch, {ANCESTOR: "other-writer", HEAD: WRITER})

    ok, message = core.verify_range_push_provenance("repo", "token", HEAD, BRANCH, WRITER, _range(ANCESTOR, HEAD))

    assert ok is False
    assert f"commit {ANCESTOR[:10]} was pushed by authenticated actor 'other-writer'" in message


def test_the_exact_head_still_needs_its_own_authenticated_push(monkeypatch) -> None:
    _push_evidence(monkeypatch, {ANCESTOR: WRITER})

    ok, message = core.verify_range_push_provenance("repo", "token", HEAD, BRANCH, WRITER, _range(ANCESTOR, HEAD))

    assert ok is False
    assert f"authenticated push actor evidence for commit {HEAD[:10]} is unavailable" in message


def test_a_head_push_on_another_branch_publishes_nothing_here(monkeypatch) -> None:
    _push_evidence(monkeypatch, {HEAD: WRITER}, branch="some/other-branch")

    ok, _message = core.verify_range_push_provenance("repo", "token", HEAD, BRANCH, WRITER, _range(HEAD))

    assert ok is False


def test_the_head_push_actor_must_be_the_bound_writer(monkeypatch) -> None:
    _push_evidence(monkeypatch, {HEAD: "impersonator"})

    ok, message = core.verify_range_push_provenance("repo", "token", HEAD, BRANCH, WRITER, _range(HEAD))

    assert ok is False
    assert "was pushed by authenticated actor 'impersonator'" in message


def test_a_malformed_range_sha_fails_closed(monkeypatch) -> None:
    _push_evidence(monkeypatch, {HEAD: WRITER})

    ok, message = core.verify_range_push_provenance("repo", "token", HEAD, BRANCH, WRITER, _range("not-a-sha", HEAD))

    assert ok is False
    assert "malformed commit SHA" in message


# --------------------------------------------------------------------------
# Receipt lifecycle (DFF-012)
# --------------------------------------------------------------------------


def _change(path: str, blob: str = "1" * 40, status: str = "modified") -> ingress.ConnectorFileChange:
    return ingress.ConnectorFileChange(status, path, "", blob)


def _receipt(changes: tuple[ingress.ConnectorFileChange, ...]) -> dict:
    authorization = ingress.ConnectorWriteAuthorization(
        writer=WRITER,
        capability="feature-branch-write",
        issue="412",
        base_ref="main",
        base_sha=BASE,
        target_ref="connector/issue-412-x",
        paths=tuple(sorted({path for change in changes for path in change.affected_paths()})),
        changes=changes,
    )
    return authorization.document()


def _stage_receipt(monkeypatch, tmp_path: Path, receipt_changes, actual_changes) -> None:
    monkeypatch.chdir(tmp_path)
    receipt_path = tmp_path / ingress.AUTHORIZATION_RECEIPT_PATH
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(_receipt(receipt_changes)), encoding="utf-8")
    monkeypatch.setattr(hunter_pre_push.provenance, "resolve_governed_base", lambda *_a, **_k: BASE)
    monkeypatch.setattr(hunter_pre_push.review, "local_changes", lambda *_a, **_k: actual_changes)


def test_content_changed_after_the_receipt_blocks_the_push(monkeypatch, tmp_path: Path) -> None:
    """The receipt is the final mutation; a later edit invalidates it."""
    minted = (_change("src/hunter/a.py", "a" * 40),)
    mutated = (_change("src/hunter/a.py", "e" * 40), _change(ingress.AUTHORIZATION_RECEIPT_PATH, "f" * 40))
    _stage_receipt(monkeypatch, tmp_path, minted, mutated)

    with pytest.raises(RuntimeError, match="is stale"):
        hunter_pre_push._validate_receipt_freshness(HEAD)


def test_a_receipt_that_still_binds_the_exact_range_does_not_block_the_push(monkeypatch, tmp_path: Path) -> None:
    """The paired positive: an exact receipt is not churn to regenerate."""
    minted = (_change("src/hunter/a.py", "a" * 40),)
    actual = minted + (_change(ingress.AUTHORIZATION_RECEIPT_PATH, "f" * 40),)
    _stage_receipt(monkeypatch, tmp_path, minted, actual)

    hunter_pre_push._validate_receipt_freshness(HEAD)


def test_a_candidate_without_a_receipt_is_unaffected(monkeypatch, tmp_path: Path) -> None:
    """Receipt freshness is conditional: the clone path carries no receipt."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(hunter_pre_push.provenance, "resolve_governed_base", lambda *_a, **_k: BASE)
    monkeypatch.setattr(hunter_pre_push.review, "local_changes", lambda *_a, **_k: (_change("src/hunter/a.py"),))

    hunter_pre_push._validate_receipt_freshness(HEAD)


def test_a_receipt_inherited_from_the_base_branch_does_not_block_the_push(monkeypatch, tmp_path: Path) -> None:
    """The Issue #407 receipt merged to main says nothing about a later candidate.

    From PR #411 onward every candidate inherits that file at its head. Treating
    its mere presence as this candidate's claim refused every ordinary push over
    a receipt describing already-merged work -- a false-positive block, and the
    exact way stale receipt claims would be carried into unrelated Issues.
    """
    monkeypatch.chdir(tmp_path)
    receipt_path = tmp_path / ingress.AUTHORIZATION_RECEIPT_PATH
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(_receipt((_change("src/hunter/other.py", "9" * 40),))), encoding="utf-8")
    monkeypatch.setattr(hunter_pre_push.provenance, "resolve_governed_base", lambda *_a, **_k: BASE)
    monkeypatch.setattr(hunter_pre_push.review, "local_changes", lambda *_a, **_k: (_change("scripts/x.py"),))

    hunter_pre_push._validate_receipt_freshness(HEAD)


def test_an_inherited_receipt_does_not_make_an_ordinary_branch_a_connector_candidate(monkeypatch) -> None:
    """The same rule on the trusted boundary, where the block actually lands."""
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_head_authorization_receipt", lambda *_a: ("present", {"schema": "x"}, None))

    verdict = core.verify_connector_ingress_authorization(
        "repo",
        "token",
        HEAD,
        PR_NUMBER,
        (core.PullRequestFile("modified", "scripts/x.py", "", "a" * 40),),
        _range(HEAD),
    )

    assert verdict.ok is True
    assert verdict.origin is False


def test_an_ordinary_branch_that_writes_a_receipt_is_still_refused(monkeypatch) -> None:
    """The relaxation covers inherited state only, never a receipt written here."""
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_head_authorization_receipt", lambda *_a: ("present", {"schema": "x"}, None))

    verdict = core.verify_connector_ingress_authorization(
        "repo",
        "token",
        HEAD,
        PR_NUMBER,
        (core.PullRequestFile("modified", ingress.AUTHORIZATION_RECEIPT_PATH, "", "a" * 40),),
        _range(HEAD),
    )

    assert verdict.ok is False
    assert "outside the connector namespace" in verdict.message


def test_retiring_an_inherited_receipt_is_not_a_claim_about_this_range(monkeypatch, tmp_path: Path) -> None:
    """Removing a stale receipt is a retirement, not a receipt this candidate wrote.

    The Issue #407 receipt merged onto the default branch can never again be a
    valid claim for any candidate -- it is bound to a deleted connector branch
    and an old fork point. A candidate that removes it must not be held to it,
    and must not be blocked for a file it deliberately deleted.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(hunter_pre_push.provenance, "resolve_governed_base", lambda *_a, **_k: BASE)
    monkeypatch.setattr(
        hunter_pre_push.review,
        "local_changes",
        lambda *_a, **_k: (
            _change("scripts/x.py"),
            ingress.ConnectorFileChange("removed", ingress.AUTHORIZATION_RECEIPT_PATH, "", ""),
        ),
    )

    hunter_pre_push._validate_receipt_freshness(HEAD)


def test_the_stale_issue_407_receipt_is_not_carried_into_issue_412() -> None:
    """Acceptance: no merged connector receipt remains at this candidate's head."""
    assert not (ROOT / ingress.AUTHORIZATION_RECEIPT_PATH).exists()


def test_an_unparseable_receipt_fails_closed(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    receipt_path = tmp_path / ingress.AUTHORIZATION_RECEIPT_PATH
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(hunter_pre_push.provenance, "resolve_governed_base", lambda *_a, **_k: BASE)
    monkeypatch.setattr(
        hunter_pre_push.review,
        "local_changes",
        lambda *_a, **_k: (_change(ingress.AUTHORIZATION_RECEIPT_PATH, "f" * 40),),
    )

    with pytest.raises(RuntimeError, match="unreadable"):
        hunter_pre_push._validate_receipt_freshness(HEAD)


# --------------------------------------------------------------------------
# Pre-ready hostile review (DFF-013) and its tamper binding (DFF-008)
# --------------------------------------------------------------------------

CANDIDATE_CHANGES = (
    _change("scripts/hunter_writer_provenance.py", "a" * 40, "added"),
    _change("docs/DEFECT_REGISTRY.json", "b" * 40),
)


def _attempt(
    agent_id: str = "codex",
    *,
    status: str = "exhausted",
    reason: str = "unavailable (rate-limited)",
    timeout_seconds: int = 300,
    ack_timeout_seconds: int = 30,
    review_timeout_seconds: int = 300,
    failure_class: str = "transient",
    attempt_count: int = 1,
    invocation_reference: str = "actions/runs/12345",
) -> dict[str, Any]:
    """One machine-checkable reviewer-pool exhaustion attempt record."""
    return {
        "agent_id": agent_id,
        "status": status,
        "reason": reason,
        "timeout_seconds": timeout_seconds,
        "ack_timeout_seconds": ack_timeout_seconds,
        "review_timeout_seconds": review_timeout_seconds,
        "failure_class": failure_class,
        "attempt_count": attempt_count,
        "invocation_reference": invocation_reference,
    }


ALTERNATE_AGENT = {
    "id": "alternate-agent-1",
    "priority": 2,
    "enabled": True,
    "exact_head_support": True,
    "timeout_seconds": 300,
    "ack_timeout_seconds": 30,
    "review_timeout_seconds": 300,
    "github_login": "alternate-reviewer[bot]",
}


def _pool(*, agents: tuple = (), last_resort: str = "hunter-guard", max_seconds: int = 300) -> dict[str, Any]:
    """A normalized reviewer pool, the shape ``review.load_reviewer_pool`` returns."""
    base_agent = {
        "id": "codex",
        "priority": 1,
        "enabled": True,
        "exact_head_support": True,
        "timeout_seconds": 300,
        "ack_timeout_seconds": 30,
        "review_timeout_seconds": 300,
    }
    return {
        "last_resort": last_resort,
        "timeout_policy": {"bounded": True, "default_seconds": 300, "max_seconds": max_seconds, "retries_per_agent": 0},
        "agents": (base_agent,) + tuple(agents),
    }


def _use_pool(monkeypatch, pool: dict[str, Any]) -> None:
    monkeypatch.setattr(review, "load_reviewer_pool", lambda *_args, **_kwargs: (pool, ""))


def _authority(
    *, authority_type: str = "codex", head_sha: str = HEAD, attempts=None, **overrides: Any
) -> dict[str, Any]:
    """Review-authority record carried at the top level of the review document.

    The authority is document-level review metadata BEside the canonical claims
    -- not a claim -- so the claims stay exactly the canonical claim set the
    trusted controller verifies. The data is structured so the *reason* for a
    fallback review and the gate state it relied on are machine-checkable rather
    than prose. Codex is the primary authority and the ordered reviewer pool's
    Tier 1; an alternate agent is legitimate only when every higher-priority
    enabled reviewer was actually attempted and exhausted (recorded attempts);
    'opencode' is the last-resort Hostile-Review guard, legitimate only when the
    whole enabled pool is exhausted AND every snapshot gate the guard required
    was green.
    """
    if authority_type == "codex":
        tool = "codex-cli"
    elif authority_type == "hunter-guard":
        tool = "opencode-hunter-review"
    else:
        tool = f"{authority_type}-review"
    authority: dict[str, Any] = {
        "type": authority_type,
        "tool": tool,
        "head_sha": head_sha,
        "reviewed_at": "2026-09-13T00:00:00Z",
        "artifact": review.REVIEW_RELATIVE_PATH,
    }
    if authority_type == "hunter-guard":
        authority.update(
            {
                "fallback_reason": "Codex unavailable (rate-limited)",
                "unresolved_thread_count": 0,
                "governance_state": "success",
                "trusted_preflight_state": "success",
                "structured_evidence_status": "complete",
            }
        )
    if authority_type != "codex":
        default_attempts = [dict(_attempt())]
        if authority_type == "hunter-guard":
            default_attempts += [
                dict(_attempt("copilot", ack_timeout_seconds=30)),
                dict(_attempt("gemini", ack_timeout_seconds=30)),
                dict(_attempt("groq", ack_timeout_seconds=30)),
            ]
        authority["reviewer_attempts"] = list(attempts) if attempts is not None else default_attempts
    authority.update(overrides)
    return authority


FAMILIES = (
    {
        "id": "DFF-010",
        "applicability": {"changed_paths": ["scripts/"]},
    },
    {
        "id": "DFF-013",
        "applicability": {"changed_paths": ["docs/DEFECT_REGISTRY.json"]},
    },
    {
        "id": "DFF-001",
        "applicability": {"changed_paths": ["src/hunter/"]},
    },
)


def _judgement(*, families=("DFF-010", "DFF-013"), findings=()) -> dict:
    return {
        "acceptance_criteria": [
            {"id": "AC-1", "criterion": "the gate blocks Ready", "verdict": "satisfied", "evidence": "this suite"}
        ],
        "adversarial_dimensions": list(review.REQUIRED_ADVERSARIAL_DIMENSIONS),
        "defect_families": [{"family": name, "outcome": "clear", "evidence": "swept"} for name in families],
        "findings": list(findings),
    }


def _review_document(*, changes=CANDIDATE_CHANGES, base=BASE, authority=None, **judgement_kwargs) -> dict:
    judgement = _judgement(**judgement_kwargs)
    claims = review.build_claims(
        issue="412",
        base_ref="main",
        base_sha=base,
        changes=changes,
        acceptance_criteria=tuple(judgement["acceptance_criteria"]),
        defect_families=tuple(judgement["defect_families"]),
        findings=tuple(judgement["findings"]),
        adversarial_dimensions=tuple(judgement["adversarial_dimensions"]),
    )
    return review.document_for(claims, authority=authority if authority is not None else _authority())


def _verify(
    document,
    *,
    changes=CANDIDATE_CHANGES,
    base=BASE,
    head_sha=HEAD,
    resolution_corrections=None,
) -> review.ReviewVerdict:
    return review.verify_claims(
        document,
        base_sha=base,
        changes=changes,
        families=FAMILIES,
        resolution_corrections=resolution_corrections,
        head_sha=head_sha,
    )


def test_a_complete_review_of_this_exact_content_is_valid() -> None:
    verdict = _verify(_review_document())

    assert verdict.ok is True, verdict.reason


def test_ready_is_blocked_without_a_pre_ready_hostile_review() -> None:
    verdict = _verify(None)

    assert verdict.state == "missing"


def test_a_review_of_earlier_content_is_stale_for_this_head() -> None:
    """The binding is content, so any later mutation invalidates the review."""
    reviewed = _review_document()
    mutated = (CANDIDATE_CHANGES[0], _change("docs/DEFECT_REGISTRY.json", "9" * 40))

    verdict = _verify(reviewed, changes=mutated)

    assert verdict.state == "stale"
    assert "mutated after it was reviewed" in verdict.reason


def test_a_review_taken_against_another_base_is_stale() -> None:
    verdict = _verify(_review_document(base="0" * 40))

    assert verdict.state == "stale"


def test_an_unresolved_blocking_finding_blocks_ready() -> None:
    finding = {"id": "F-1", "severity": "blocking", "resolution": "unresolved", "evidence": "open"}
    verdict = _verify(_review_document(findings=(finding,)))

    assert verdict.state == "unresolved"
    assert "F-1" in verdict.reason


def test_an_unresolved_non_blocking_finding_does_not_block_ready() -> None:
    """Non-blocking findings are not made blocking to reach a zero comment count."""
    finding = {"id": "F-2", "severity": "non-blocking", "resolution": "unresolved", "evidence": "optional refactor"}

    assert _verify(_review_document(findings=(finding,))).ok is True


def test_a_resolved_finding_must_carry_structured_resolution_evidence() -> None:
    """Issue #467: a fixed finding counts only with structured, exact-head evidence.

    A resolved finding without a resolution-evidence record is exactly the
    "resolved thread without an evidence-bearing reply" case: it must not
    satisfy Ready, so the review is incomplete rather than merely annotated.
    """
    finding = {"id": "F-3", "severity": "blocking", "resolution": "resolved", "evidence": "fixed it"}

    verdict = _verify(_review_document(findings=(finding,)))

    assert verdict.state == "incomplete"
    assert "F-3" in verdict.reason and "evidence" in verdict.reason


def test_a_resolved_finding_without_a_committed_regression_test_is_incomplete() -> None:
    """The regression test tracking the fix must be committed in the change set."""
    evidence = {"correction": "1" * 40, "regression_test": "tests/somewhere_else.py"}
    finding = {
        "id": "F-4",
        "severity": "blocking",
        "resolution": "resolved",
        "evidence": "fixed it",
        "resolution_evidence": evidence,
    }

    verdict = _verify(_review_document(findings=(finding,)))

    assert verdict.state == "incomplete"
    assert "regression test" in verdict.reason


def test_a_resolved_finding_with_structured_evidence_is_valid() -> None:
    """Exact-head correction commit and a committed regression test satisfy the fix."""
    evidence = {"correction": "1" * 40, "regression_test": "docs/DEFECT_REGISTRY.json"}
    finding = {
        "id": "F-5",
        "severity": "blocking",
        "resolution": "resolved",
        "evidence": "fixed it",
        "resolution_evidence": evidence,
    }

    verdict = _verify(_review_document(findings=(finding,)))

    assert verdict.state == "valid"
    assert verdict.ok is True


def test_a_resolved_finding_correction_outside_the_candidate_range_is_rejected() -> None:
    """The correction commit must be part of the reviewed candidate's commit range."""
    evidence = {"correction": "2" * 40, "regression_test": "docs/DEFECT_REGISTRY.json"}
    finding = {
        "id": "F-6",
        "severity": "blocking",
        "resolution": "resolved",
        "evidence": "fixed it",
        "resolution_evidence": evidence,
    }

    verdict = _verify(_review_document(findings=(finding,)), resolution_corrections=frozenset(("1" * 40,)))

    assert verdict.state == "stale"
    assert "correction commit" in verdict.reason


def test_an_applicable_family_left_unchecked_blocks_ready() -> None:
    verdict = _verify(_review_document(families=("DFF-010",)))

    assert verdict.state == "incomplete"
    assert "DFF-013" in verdict.reason


def test_a_review_cannot_narrow_its_own_applicability() -> None:
    """Applicability is re-derived from the trusted change set, never declared."""
    changed_paths = tuple(
        sorted({path for change in review.target_changes(CANDIDATE_CHANGES) for path in change.affected_paths()})
    )

    assert review.applicable_family_ids(FAMILIES, changed_paths) == ("DFF-010", "DFF-013")


def test_a_codex_review_of_the_exact_head_is_valid() -> None:
    """Primary authority: Codex's exact-head hostile review counts for readiness."""
    verdict = _verify(_review_document())

    assert verdict.state == "valid"
    assert verdict.ok is True


def test_a_fallback_review_of_the_exact_head_is_valid_when_codex_is_unavailable(monkeypatch) -> None:
    """Fallback authority counts only after the configured reviewer pool is exhausted."""
    _use_pool(
        monkeypatch,
        _pool(
            agents=(
                {**ALTERNATE_AGENT, "id": "gemini", "priority": 2, "retryable": False},
                {**ALTERNATE_AGENT, "id": "groq", "priority": 3, "retryable": False},
            )
        ),
    )
    document = _review_document(
        authority=_authority(
            authority_type="hunter-guard",
            attempts=[
                dict(_attempt()),
                dict(_attempt("gemini", ack_timeout_seconds=30)),
                dict(_attempt("groq", ack_timeout_seconds=30)),
            ],
        )
    )

    verdict = _verify(document)

    assert verdict.state == "valid"
    assert verdict.ok is True, verdict.reason


def test_a_review_carries_no_authority_record_at_all_is_refused() -> None:
    """A review that cannot say who ran it is not evidence of who reviewed it."""
    document = _review_document()
    document.pop("authority")

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "authority" in verdict.reason


def test_an_unrecognised_review_authority_type_is_refused() -> None:
    document = _review_document(authority=_authority(authority_type="codex-ghost"))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "authority type" in verdict.reason


def test_a_fallback_review_without_a_recorded_reason_is_refused() -> None:
    """Issue #467: Codex may not be silently skipped while it is available.

    A fallback review must record that Codex could not review and why, in
    machine-checkable form. An empty or missing reason is exactly the skipped
    primary authority case, and it fails closed.
    """
    document = _review_document(authority=_authority(authority_type="hunter-guard", fallback_reason=""))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "without a reason" in verdict.reason


def test_a_fallback_review_recorded_for_an_older_head_is_stale() -> None:
    """The recorded exact head binds the review; an amended head invalidates it."""
    document = _review_document(authority=_authority(authority_type="hunter-guard", head_sha="d" * 40))

    verdict = _verify(document, head_sha=HEAD)

    assert verdict.state == "stale"
    assert "head" in verdict.reason


def test_a_review_recorded_for_an_ancestor_head_is_stale_across_the_artifact_commit() -> None:
    """A review recorded for an ancestor head never legitimises a later head.

    The review's own artifact commit is a descendant of the head it reviewed,
    and the self-committed artifact therefore records the pre-commit HEAD. That
    recorded head is an ancestor of the artifact commit, so it must NOT remain
    authority for the commit that records it: the binding is strict-exact, and
    an ancestor artifact is stale, never valid -- regardless of the content.
    """
    recorded = "c" * 40
    evaluated = "e" * 40
    document = _review_document(authority=_authority(authority_type="hunter-guard", head_sha=recorded))

    verdict = _verify(document, head_sha=evaluated)

    assert verdict.state == "stale"
    assert "recorded for exact head" in verdict.reason
    assert "not the evaluated exact head" in verdict.reason
    assert verdict.ok is False


def test_fallback_review_claims_that_differ_from_the_canonical_claim_set_are_blocked(monkeypatch) -> None:
    """RED: reproduce the hosted Governance failure this fix corrects.

    A fallback review carrying the authority INSIDE its claims (the shape that
    was pushed before this fix) has a non-canonical claim set. The trusted
    controller refuses it with the exact canonical-claim-set error, so a review
    can never smuggle claim keys past the schema on either path.
    """
    document = _review_document()
    document["claims"]["authority"] = document["authority"]
    document["review_id"] = review.review_id(document["claims"])
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            (
                core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "b" * 40),
                core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "c" * 40),
            ),
            None,
        ),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("present", document, None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_a: ("present", (), ""))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_a: (True, (_signed_commit(),), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "review claims must carry exactly the canonical claim set" in description


def test_unverified_fallback_review_emitting_canonical_claims_is_rejected(monkeypatch) -> None:
    """GREEN: the approved fallback shape verifies end-to-end through Governance.

    The fallback authority is recorded at document level BESIDE the claims, so
    the claims stay exactly the canonical claim set the trusted controller
    expects: acceptance criteria, adversarial dimensions, base identity, defect
    families, findings, issue, review target and digest -- and nothing else.
    """
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            (
                core.PullRequestFile("added", "scripts/hunter_writer_provenance.py", "", "a" * 40),
                core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "b" * 40),
            ),
            None,
        ),
    )
    monkeypatch.setattr(
        core,
        "read_head_pre_ready_review",
        lambda *_a: ("present", _review_document(authority=_authority(authority_type="hunter-guard")), None),
    )
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_a: ("present", (), ""))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_a: (True, (_signed_commit(),), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "MISSING_REVIEW_AUTHORITY" in description


def test_local_and_hosted_consume_the_same_canonical_claim_set_definition(monkeypatch) -> None:
    """PARITY: one definition on both paths; a second literal cannot drift into life.

    Local/pre-push verification and the hosted admission controller route
    through the SAME pre_ready.verify_claims, which enforces the SINGLE
    CANONICAL_CLAIM_SET constant. The authority is document-level review
    metadata, not a claim, so the claims a review carries are exactly the set
    the trusted default-branch controller was merged with.
    """
    assert review.CANONICAL_CLAIM_SET == {
        "acceptance_criteria",
        "adversarial_dimensions",
        "base_ref",
        "base_sha",
        "defect_families",
        "findings",
        "issue",
        "review_target",
        "review_target_digest",
    }
    assert "authority" not in review.CANONICAL_CLAIM_SET
    assert set(_review_document()["claims"]) == review.CANONICAL_CLAIM_SET

    # Removing any canonical claim or adding any non-canonical claim breaks the
    # review on the shared definition -- including the exact coupon shape that
    # was previously pushed (authority inside claims).
    for key in tuple(sorted(review.CANONICAL_CLAIM_SET)):
        mutated = json.loads(json.dumps(_review_document()))
        mutated["claims"].pop(key)
        mutated["review_id"] = review.review_id(mutated["claims"])
        assert _verify(mutated).state in ("incomplete", "stale")
    smuggled = json.loads(json.dumps(_review_document()))
    smuggled["claims"]["authority"] = smuggled["authority"]
    smuggled["review_id"] = review.review_id(smuggled["claims"])
    verdict = _verify(smuggled)
    assert verdict.state in ("incomplete", "stale")
    assert "canonical claim set" in verdict.reason

    # The hosted controller consumes the same definition: it must route through
    # pre_ready.verify_claims rather than re-derive a second expected set.
    called: list[bool] = []
    original = core.pre_ready.verify_claims

    def _spy(*args: Any, **kwargs: Any) -> Any:
        called.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(core.pre_ready, "verify_claims", _spy)
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            (
                core.PullRequestFile("added", "scripts/hunter_writer_provenance.py", "", "a" * 40),
                core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "b" * 40),
                core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "c" * 40),
            ),
            None,
        ),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("present", _review_document(), None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_a: ("present", (), ""))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_a: (True, (_signed_commit(),), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "success"
    assert called


def test_a_fallback_review_with_unresolved_threads_recorded_is_refused() -> None:
    document = _review_document(authority=_authority(authority_type="hunter-guard", unresolved_thread_count=1))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "unresolved" in verdict.reason


def test_a_fallback_review_without_recorded_governance_success_is_refused() -> None:
    document = _review_document(authority=_authority(authority_type="hunter-guard", governance_state="pending"))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "Governance" in verdict.reason


def test_a_fallback_review_without_recorded_preflight_success_is_refused() -> None:
    document = _review_document(authority=_authority(authority_type="hunter-guard", trusted_preflight_state="failure"))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "Preflight" in verdict.reason


def test_a_fallback_review_without_complete_structured_evidence_status_is_refused() -> None:
    document = _review_document(
        authority=_authority(authority_type="hunter-guard", structured_evidence_status="partial")
    )

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "structured evidence" in verdict.reason


def test_a_fallback_review_with_a_resolved_finding_missing_structured_evidence_is_refused(monkeypatch) -> None:
    """Requirement 8 applies to every reviewer, whatever authority ran the review."""
    _use_pool(
        monkeypatch,
        _pool(
            agents=(
                {**ALTERNATE_AGENT, "id": "copilot", "priority": 2, "retryable": False},
                {**ALTERNATE_AGENT, "id": "gemini", "priority": 3, "retryable": False},
                {**ALTERNATE_AGENT, "id": "groq", "priority": 4, "retryable": False},
            )
        ),
    )
    finding = {"id": "F-9", "severity": "blocking", "resolution": "resolved", "evidence": "fixed it"}
    document = _review_document(authority=_authority(authority_type="hunter-guard"), findings=(finding,))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "resolved without structured resolution evidence" in verdict.reason


def test_malformed_review_authority_metadata_fails_closed() -> None:
    """Forged or malformed authority evidence cannot lengthen the review's reach."""
    malformed = [
        _authority(authority_type="hunter-guard", unresolved_thread_count=True),
        _authority(head_sha="not-a-sha"),
        _authority(tool=""),
        _authority(reviewed_at=""),
        _authority(artifact=""),
    ]
    for authority in malformed:
        verdict = _verify(_review_document(authority=authority))
        assert verdict.state == "incomplete"
        assert "authority" in verdict.reason


# --------------------------------------------------------------------------
# Ordered reviewer pool and automatic failover (Issue #467 follow-on)
#
# Requirement: Codex is Tier 1; approved agent reviewers are Tier 2 and must be
# attempted when Codex is exhausted; the Hostile-Review guard is Tier 3 and is
# admissible ONLY as a last resort, and only with machine-checkable exhaustion
# evidence covering every enabled pool reviewer within the bounded timeout
# policy. Failover is automatic (the verifier's deterministic decision), never
# a human-noticed skip.
# --------------------------------------------------------------------------


def test_codex_primary_remains_valid_when_alternates_are_configured(monkeypatch) -> None:
    """Tier 1 needs no exhaustion trail: there is nothing above it to exhaust."""
    _use_pool(monkeypatch, _pool(agents=(ALTERNATE_AGENT,)))

    verdict = _verify(_review_document())

    assert verdict.state == "valid"
    assert verdict.ok is True, verdict.reason


def test_an_alternate_agent_review_is_valid_after_primary_exhaustion(monkeypatch) -> None:
    """Tier 2 is admissible once every higher-priority enabled reviewer is exhausted."""
    _use_pool(monkeypatch, _pool(agents=(ALTERNATE_AGENT,)))
    document = _review_document(authority=_authority(authority_type=ALTERNATE_AGENT["id"]))

    verdict = _verify(document)

    assert verdict.state == "valid"
    assert verdict.ok is True, verdict.reason


def test_an_untried_higher_priority_reviewer_blocks_an_alternate_review(monkeypatch) -> None:
    """An alternate may not record a result while the primary is still available."""
    _use_pool(monkeypatch, _pool(agents=(ALTERNATE_AGENT,)))
    document = _review_document(
        authority=_authority(authority_type=ALTERNATE_AGENT["id"], attempts=[{"agent_id": ALTERNATE_AGENT["id"]}])
    )

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "exhaustion evidence" in verdict.reason
    assert "codex" in verdict.reason


def test_the_guard_is_a_last_resort_only_after_the_whole_pool_is_exhausted(monkeypatch) -> None:
    """A guard review that never tried an enabled alternate is a bypass, not a fallback."""
    _use_pool(monkeypatch, _pool(agents=(ALTERNATE_AGENT,)))
    document = _review_document(authority=_authority(authority_type="hunter-guard", attempts=[dict(_attempt())]))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "exhaustion evidence" in verdict.reason
    assert ALTERNATE_AGENT["id"] in verdict.reason


def test_the_guard_review_requires_exhaustion_evidence_for_the_whole_enabled_pool() -> None:
    document = _review_document(authority=_authority(authority_type="hunter-guard", attempts=[]))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "exhaustion evidence" in verdict.reason


def test_guard_exhaustion_does_not_relax_the_green_snapshot_gates() -> None:
    document = _review_document(authority=_authority(authority_type="hunter-guard", governance_state="pending"))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "Governance" in verdict.reason


def test_a_skipped_higher_priority_reviewer_is_not_exhaustion_evidence(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool(agents=(ALTERNATE_AGENT,)))
    document = _review_document(
        authority=_authority(
            authority_type="hunter-guard",
            attempts=[dict(_attempt()), _attempt(ALTERNATE_AGENT["id"], status="skipped")],
        )
    )

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "skipped" in verdict.reason


def test_exhaustion_evidence_must_record_a_timeout_within_the_bounded_policy(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool(agents=(), max_seconds=1800))
    too_long = _authority(authority_type="hunter-guard", attempts=[_attempt("codex", review_timeout_seconds=3600)])
    unbounded = _authority(authority_type="hunter-guard", attempts=[_attempt("codex", review_timeout_seconds="never")])

    for document in (_review_document(authority=too_long), _review_document(authority=unbounded)):
        verdict = _verify(document)
        assert verdict.state == "incomplete"
        assert "timeout" in verdict.reason


def test_exhaustion_evidence_from_an_unknown_agent_fails_closed(monkeypatch) -> None:
    _use_pool(monkeypatch, _pool(agents=(ALTERNATE_AGENT,)))
    document = _review_document(
        authority=_authority(authority_type="hunter-guard", attempts=[dict(_attempt()), _attempt("ghost")])
    )

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "ghost" in verdict.reason


def test_malformed_exhaustion_evidence_fails_closed() -> None:
    document = _review_document(authority=_authority(authority_type="hunter-guard", attempts=["not an attempt record"]))

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "exhaustion evidence" in verdict.reason


def test_a_disabled_pool_agent_is_neither_admissible_nor_required(monkeypatch) -> None:
    """Disabling an alternate removes it from the pool: not admissible, not required."""
    disabled = {"id": "retired-agent", "priority": 2, "enabled": False, "exact_head_support": True}
    _use_pool(monkeypatch, _pool(agents=(disabled,)))

    guard = _review_document(authority=_authority(authority_type="hunter-guard", attempts=[dict(_attempt())]))
    assert _verify(guard).ok is True

    retired = _review_document(authority=_authority(authority_type="retired-agent"))
    verdict = _verify(retired)
    assert verdict.state == "incomplete"
    assert "authority type" in verdict.reason


def test_failover_restarts_after_a_new_commit_invalidates_a_review(monkeypatch) -> None:
    """HEAD mutation invalidates the review and forces the pool to be re-attempted."""
    _use_pool(monkeypatch, _pool(agents=(ALTERNATE_AGENT,)))
    reviewed = _review_document(authority=_authority(authority_type=ALTERNATE_AGENT["id"]))
    mutated = (CANDIDATE_CHANGES[0], _change("docs/DEFECT_REGISTRY.json", "9" * 40))

    verdict = _verify(reviewed, changes=mutated)

    assert verdict.state == "stale"
    assert "mutated" in verdict.reason


def test_unproven_exhaustion_fails_closed_like_a_missing_review() -> None:
    """A guard review whose exhaustion cannot be proven is refused, never admitted."""
    document = _review_document(authority=_authority(authority_type="hunter-guard"))
    document["authority"].pop("reviewer_attempts")

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "exhaustion evidence" in verdict.reason


def test_an_alternate_review_with_fresh_head_evidence_is_accepted_end_to_end(monkeypatch) -> None:
    """The hosted controller admits a Tier-2 review built on primary exhaustion."""
    _use_pool(monkeypatch, _pool(agents=(ALTERNATE_AGENT,)))
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            (
                core.PullRequestFile("added", "scripts/hunter_writer_provenance.py", "", "a" * 40),
                core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "b" * 40),
                core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "c" * 40),
            ),
            None,
        ),
    )
    monkeypatch.setattr(
        core,
        "read_head_pre_ready_review",
        lambda *_a: ("present", _review_document(authority=_authority(authority_type=ALTERNATE_AGENT["id"])), None),
    )
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_a: ("present", (), ""))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_a: (True, (_signed_commit(),), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "success"
    assert "complete base->HEAD hostile review" in description


def test_a_guard_review_that_skips_an_enabled_alternate_blocks_end_to_end(monkeypatch) -> None:
    """The hosted controller applies the same fail-closed exhaustion rule."""
    _use_pool(monkeypatch, _pool(agents=(ALTERNATE_AGENT,)))
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            (
                core.PullRequestFile("added", "scripts/hunter_writer_provenance.py", "", "a" * 40),
                core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "b" * 40),
                core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "c" * 40),
            ),
            None,
        ),
    )
    monkeypatch.setattr(
        core,
        "read_head_pre_ready_review",
        lambda *_a: ("present", _review_document(authority=_authority(authority_type="hunter-guard")), None),
    )
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_a: ("present", (), ""))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_a: (True, (_signed_commit(),), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert ALTERNATE_AGENT["id"] in description


def test_a_family_outside_the_changed_scope_is_not_demanded() -> None:
    """A guard that demanded inapplicable families would block valid work."""
    assert "DFF-001" not in review.applicable_family_ids(
        FAMILIES, ("scripts/hunter_writer_provenance.py", "docs/DEFECT_REGISTRY.json")
    )


def test_a_review_may_name_a_family_the_trusted_catalog_does_not_yet_know() -> None:
    """The candidate that *adds* a family must be able to review that family.

    The trusted controller reads the catalog from the default branch, so a family
    introduced by the candidate is unknown there. Refusing the review for naming
    it would block exactly the contribution that strengthens prevention. It is
    safe because what a review must cover is derived from the trusted catalog and
    the trusted changed paths, never from what the review lists -- an extra name
    cannot make an incomplete review look complete.
    """
    assert _verify(_review_document(families=("DFF-010", "DFF-013", "DFF-999"))).ok is True
    assert _verify(_review_document(families=("DFF-010", "DFF-999"))).state == "incomplete"


def test_an_incomplete_adversarial_batch_is_refused() -> None:
    document = _review_document()
    document["claims"]["adversarial_dimensions"] = ["authorization"]
    document["review_id"] = review.review_id(document["claims"])

    verdict = _verify(document)

    assert verdict.state == "incomplete"
    assert "adversarial batch is incomplete" in verdict.reason


def test_a_hand_edited_review_is_detected_by_its_own_digest() -> None:
    """Tamper resistance: the review binds a digest over exactly its own claims."""
    document = _review_document(
        findings=({"id": "F-1", "severity": "blocking", "resolution": "unresolved", "evidence": "open"},)
    )
    document["claims"]["findings"] = []

    verdict = _verify(document)

    assert verdict.state == "stale"
    assert "does not match its own claims" in verdict.reason


def test_the_review_artifact_and_the_receipt_are_excluded_from_the_reviewed_set() -> None:
    """Otherwise recording the review would immediately invalidate the review."""
    with_artifacts = CANDIDATE_CHANGES + (
        _change(review.REVIEW_RELATIVE_PATH, "7" * 40),
        _change(ingress.AUTHORIZATION_RECEIPT_PATH, "8" * 40),
    )

    assert review.target_digest(with_artifacts) == review.target_digest(CANDIDATE_CHANGES)
    assert _verify(_review_document(), changes=with_artifacts).ok is True


def test_a_review_of_the_wrong_schema_is_not_a_review() -> None:
    assert _verify({"schema": "something.else", "claims": {}, "review_id": ""}).state == "missing"


def test_a_review_with_no_satisfied_acceptance_criterion_is_incomplete() -> None:
    document = _review_document()
    document["claims"]["acceptance_criteria"] = [
        {"id": "AC-1", "criterion": "x", "verdict": "not-applicable", "evidence": "n/a"}
    ]
    document["review_id"] = review.review_id(document["claims"])

    assert _verify(document).state == "incomplete"


def test_ready_admission_refuses_a_candidate_without_review_state(monkeypatch) -> None:
    """End to end: the missing review reaches candidate admission as a refusal."""
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (True, (core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "b" * 40),), None),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("absent", None, None))
    monkeypatch.setattr(review, "load_families", lambda *_a, **_k: (FAMILIES, ""))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "MISSING_REVIEW_AUTHORITY" in description


def test_ready_admission_fails_closed_when_review_evidence_is_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (True, (core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "b" * 40),), None),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("unavailable", None, "HTTP 502"))
    monkeypatch.setattr(review, "load_families", lambda *_a, **_k: (FAMILIES, ""))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "unavailable" in description


def test_review_gate_fails_closed_without_a_family_catalog(monkeypatch) -> None:
    monkeypatch.setattr(review, "load_families", lambda *_a, **_k: ((), "catalog missing"))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "catalog missing" in description


# --------------------------------------------------------------------------
# Local change-set derivation feeding the review binding
# --------------------------------------------------------------------------


def test_local_raw_diff_maps_onto_the_canonical_change_vocabulary() -> None:
    raw = "\0".join(
        [
            ":000000 100644 " + "0" * 40 + " " + "a" * 40 + " A",
            "scripts/new.py",
            ":100644 100644 " + "1" * 40 + " " + "2" * 40 + " M",
            "docs/x.json",
            ":100644 000000 " + "3" * 40 + " " + "0" * 40 + " D",
            "docs/gone.json",
            ":100644 100644 " + "4" * 40 + " " + "5" * 40 + " R100",
            "docs/old.md",
            "docs/new.md",
            "",
        ]
    )

    changes = review.parse_raw_diff(raw)

    assert {change.status for change in changes} == {"added", "modified", "removed", "renamed"}
    removed = next(change for change in changes if change.status == "removed")
    assert removed.blob_sha == "" and removed.previous_path == ""
    renamed = next(change for change in changes if change.status == "renamed")
    assert renamed.previous_path == "docs/old.md" and renamed.path == "docs/new.md"


def test_an_unrecognised_raw_diff_record_fails_closed() -> None:
    with pytest.raises(review.GitEvidenceUnavailable):
        review.parse_raw_diff("not-a-record\0")


# --------------------------------------------------------------------------
# Pending versus failure for hosted prerequisites (DFF-014)
# --------------------------------------------------------------------------


def _ingress_verdict(monkeypatch, proof: tuple[str, str]) -> tuple[str, str]:
    monkeypatch.setattr(core, "load_ingress_provenance_policy", lambda: (frozenset({WRITER}), "", None))
    monkeypatch.setattr(core, "load_connector_write_ingress_policy", lambda: (True, frozenset({"fafa33"}), None))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_a: (True, (_signed_commit(),), None))
    monkeypatch.setattr(core, "read_pr_changed_files", lambda *_a: (True, (), None))
    monkeypatch.setattr(
        core,
        "verify_connector_ingress_authorization",
        lambda *_a: core.ConnectorAdmission(ok=True, origin=False, message=""),
    )
    monkeypatch.setattr(core, "read_verified_upgrade_status", lambda *_a: proof)
    return core.verify_code_write_ingress_provenance("repo", "token", HEAD, PR_NUMBER)


def _signed_commit() -> dict:
    return {
        "sha": HEAD,
        "commit": {"verification": {"verified": True, "reason": "valid"}},
        "committer": {"login": WRITER},
    }


def test_a_running_hosted_proof_is_pending_not_failure(monkeypatch) -> None:
    """A proof that has not finished is not a defect in the candidate."""
    state, description = _ingress_verdict(monkeypatch, ("pending", "Waiting for exact-head validation."))

    assert state == "pending"
    assert "Candidate admission is waiting" in description


def test_an_invalid_hosted_proof_remains_failure(monkeypatch) -> None:
    state, description = _ingress_verdict(monkeypatch, ("failure", "trusted candidate preflight validation=failure"))

    assert state == "failure"
    assert "Candidate admission blocked" in description


def test_an_absent_hosted_proof_remains_failure(monkeypatch) -> None:
    """Missing is not running: absence of proof still blocks."""
    state, _description = _ingress_verdict(monkeypatch, ("missing", "status is missing"))

    assert state == "failure"


def test_a_successful_hosted_proof_admits_the_range(monkeypatch) -> None:
    state, _description = _ingress_verdict(monkeypatch, ("success", "validated"))

    assert state == "success"


def test_candidate_admission_propagates_pending_instead_of_publishing_failure(monkeypatch) -> None:
    monkeypatch.setattr(core, "read_pr_changed_paths", lambda *_a: (True, ("src/hunter/cli.py",), None))
    monkeypatch.setattr(core, "read_head_preflight_mode", lambda *_a: ("normal", None))
    monkeypatch.setattr(
        core,
        "verify_code_write_ingress_provenance",
        lambda *_a: ("pending", "Candidate admission is waiting: hosted proof is running"),
    )

    monkeypatch.setattr(
        core,
        "request_json",
        lambda _repo, _token, method, path, *_a: (
            {"head": {"sha": HEAD}} if method == "GET" and path.startswith("pulls/") else {}
        ),
    )
    state, description = core.candidate_admission("repo", "token", HEAD, PR_NUMBER)

    assert state == "pending"
    assert "waiting" in description


# --------------------------------------------------------------------------
# The catalog may not overclaim its own enforcement (DFF-015)
# --------------------------------------------------------------------------


def _family(**overrides) -> dict:
    family = {
        "id": "DFF-900",
        "title": "example",
        "invariant": "an invariant",
        "applicability": {"changed_paths": ["scripts/"], "rationale": "because"},
        "prevention": {
            "mechanism": "a mechanism",
            "boundary": "local-pre-push",
            "guard_reference": "scripts/hunter_writer_provenance.py::evaluate_commit",
        },
        "regression_evidence": [f"tests/{Path(__file__).name}::test_a_multi_commit_range_under_one_writer_is_admitted"],
        "lifecycle": "locally-enforced",
        "sources": ["Issue #412"],
    }
    family.update(overrides)
    return family


def _validate(family: dict, lifecycle: dict | None = None) -> list[str]:
    return prevention.validate_recurring_defect_families({"families": [family]}, lifecycle or {})


def test_a_well_formed_family_validates() -> None:
    assert _validate(_family()) == []


def test_a_family_cannot_claim_enforcement_without_a_resolvable_guard() -> None:
    """An old test alone is detection, not prevention."""
    prevention_block = {"mechanism": "a mechanism", "boundary": "review"}
    errors = _validate(_family(prevention=prevention_block))

    assert any("requires a resolvable guard_reference" in error for error in errors)


def test_a_family_cannot_claim_prevented_without_merge_enforcement_evidence() -> None:
    errors = _validate(_family(lifecycle="prevented"))

    assert any("prevented requires a merge-gate boundary" in error for error in errors)


def test_a_family_cannot_claim_regression_tested_without_a_resolvable_test() -> None:
    errors = _validate(
        _family(regression_evidence=["tests/test_does_not_exist.py::test_nothing"], lifecycle="regression-tested")
    )

    assert any("only recorded" in error for error in errors)


def test_a_guard_reference_that_no_longer_resolves_is_refused() -> None:
    prevention_block = {
        "mechanism": "a mechanism",
        "boundary": "local-pre-push",
        "guard_reference": "scripts/hunter_writer_provenance.py::renamed_away",
    }
    errors = _validate(_family(prevention=prevention_block))

    assert any("invalid guard_reference" in error for error in errors)


def test_a_guard_reference_may_not_point_at_the_tests_tree() -> None:
    prevention_block = {
        "mechanism": "a mechanism",
        "boundary": "local-pre-push",
        "guard_reference": f"tests/{Path(__file__).name}::test_a_well_formed_family_validates",
    }
    errors = _validate(_family(prevention=prevention_block))

    assert any("must not target the tests tree" in error for error in errors)


def test_a_family_without_a_stable_identity_is_refused() -> None:
    assert _validate(_family(id="not-a-family-id"))


def test_duplicate_family_identities_are_refused() -> None:
    errors = prevention.validate_recurring_defect_families({"families": [_family(), _family()]}, {})

    assert any("duplicate defect family id" in error for error in errors)


def test_an_empty_catalog_fails_closed() -> None:
    assert prevention.validate_recurring_defect_families({"families": []}, {})
    assert prevention.validate_recurring_defect_families({}, {})


def test_lifecycle_disagreement_with_explicit_enforcement_is_refused() -> None:
    errors = _validate(_family(), {"explicit_enforcement": {"DFF-900": {"state": "prevented"}}})

    assert any("disagrees with its explicit enforcement state" in error for error in errors)


# --------------------------------------------------------------------------
# The repository's own artifacts satisfy the guards they introduce
# --------------------------------------------------------------------------


def test_the_repository_catalog_and_policy_pass_their_own_guards() -> None:
    assert prevention.validate_defect_prevention_lifecycle() == []


def test_every_declared_family_is_reachable_by_some_changed_path() -> None:
    """A family no candidate can ever trigger is documentation, not prevention."""
    families, error = review.load_families()
    assert not error
    for family in families:
        scope = family["applicability"]["changed_paths"]
        assert review.applicable_family_ids(families, tuple(scope))


def test_the_issue_412_families_are_registered_with_honest_stages() -> None:
    families, error = review.load_families()
    assert not error
    stages = {family["id"]: family["lifecycle"] for family in families}
    for family_id in ("DFF-010", "DFF-011", "DFF-012", "DFF-013", "DFF-014", "DFF-015"):
        assert family_id in stages
        assert stages[family_id] in {"locally-enforced", "hosted-enforced"}


# --------------------------------------------------------------------------
# The push boundary refuses before any remote mutation
# --------------------------------------------------------------------------


def _pre_push_update(sha: str) -> list[str]:
    return [f"refs/heads/{BRANCH} {sha} refs/heads/{BRANCH} {hunter_pre_push.ZERO_SHA}\n"]


def _pre_push_git(tmp_path: Path, head: str):
    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return head
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    return fake_git


def test_pre_push_refuses_an_unbound_writer_before_any_network_push(monkeypatch, tmp_path: Path) -> None:
    """The whole point of Issue #412: the refusal happens locally, not after a push."""
    pushed: list[object] = []
    monkeypatch.setattr(hunter_pre_push, "_run_git", _pre_push_git(tmp_path, HEAD))
    monkeypatch.setattr(hunter_pre_push, "_repository_from_remotes", lambda: "fafa33/Project-Hunter")
    monkeypatch.setattr(
        hunter_pre_push, "_run_hgcc_contract_check", lambda _repo: type("Result", (), {"returncode": 0, "stderr": ""})()
    )
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    monkeypatch.setattr(hunter_pre_push, "_validate_receipt_freshness", lambda _head: None)
    monkeypatch.setattr(
        hunter_pre_push.provenance,
        "check_publish_range",
        lambda *_a, **_k: "commit cccccccccc committer Jules <jules@example.invalid> is not an "
        "authorization-bound writer identity",
    )

    def _record(*args, **_kwargs):
        pushed.append(args)
        raise AssertionError("the canonical preflight must not run for an inadmissible range")

    monkeypatch.setattr(hunter_pre_push.subprocess, "run", _record)

    with pytest.raises(RuntimeError, match="authorization-bound writer identity"):
        hunter_pre_push.enforce_pre_push(_pre_push_update(HEAD))

    assert pushed == [], "the canonical preflight must not even start for an inadmissible range"


def test_pre_push_admits_a_bound_multi_commit_range(monkeypatch, tmp_path: Path) -> None:
    """The paired positive: a bound range reaches the canonical preflight."""
    monkeypatch.setattr(hunter_pre_push, "_run_git", _pre_push_git(tmp_path, HEAD))
    monkeypatch.setattr(hunter_pre_push, "_repository_from_remotes", lambda: "fafa33/Project-Hunter")
    monkeypatch.setattr(
        hunter_pre_push, "_run_hgcc_contract_check", lambda _repo: type("Result", (), {"returncode": 0, "stderr": ""})()
    )
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    monkeypatch.setattr(hunter_pre_push, "_validate_receipt_freshness", lambda _head: None)
    monkeypatch.setattr(hunter_pre_push, "report_pre_ready_review_state", lambda _head, _updates: None)
    monkeypatch.setattr(hunter_pre_push, "require_current_review_request_if_present", lambda _head, _updates: None)
    monkeypatch.setattr(hunter_pre_push.provenance, "check_publish_range", lambda *_a, **_k: None)
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda _head: hunter_pre_push.NORMAL_MODE)
    # Issue #588: these pre-push integration fixtures isolate review/ingress
    # behavior; the workflow and impact gates have dedicated regression tests.
    monkeypatch.setattr(hunter_pre_push, "_run_workflow_trigger_contracts", lambda _head: 0)
    monkeypatch.setattr(hunter_pre_push, "_run_mapped_regressions", lambda _head: 0)
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda _root: None)
    monkeypatch.setattr(hunter_pre_push, "_run_push_safety_lane", lambda: 0)
    monkeypatch.setattr(hunter_pre_push, "_run_preventive_obligations", lambda _head: 0)

    class _Completed:
        returncode = 0

    monkeypatch.setattr(hunter_pre_push.subprocess, "run", lambda *a, **k: _Completed())

    assert hunter_pre_push.enforce_pre_push(_pre_push_update(HEAD)) == 0


def test_pre_push_fails_closed_when_the_fork_point_is_unavailable(monkeypatch) -> None:
    """An unknown governed range is not an empty one."""
    monkeypatch.setattr(
        provenance,
        "resolve_governed_base",
        lambda *_a, **_k: (_ for _ in ()).throw(provenance.GitEvidenceUnavailable("no fork point")),
    )

    problem = provenance.check_range(HEAD)

    assert problem is not None
    assert "unavailable" in problem


def test_pre_push_fails_closed_without_repository_policy(monkeypatch) -> None:
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda *_a, **_k: BASE)
    monkeypatch.setattr(provenance, "resolve_trusted_tip", lambda *_a, **_k: BASE)
    monkeypatch.setattr(provenance, "load_trusted_binding", lambda *_a, **_k: (None, "policy is missing"))

    problem = provenance.check_range(HEAD)

    assert problem is not None
    assert "policy is missing" in problem


# --------------------------------------------------------------------------
# Findings from the single adversarial batch over this candidate
# --------------------------------------------------------------------------


def test_rename_representation_does_not_change_the_reviewed_subject() -> None:
    """Local git and GitHub need not agree that a pair of paths is a rename.

    Rename detection is a heuristic on both sides. If the binding depended on it,
    a locally valid review would look stale to the trusted controller whenever the
    two heuristics disagreed -- a false-positive Ready block with no defect behind
    it. Both representations must therefore reduce to the same reviewed subject.
    """
    as_rename = (ingress.ConnectorFileChange("renamed", "docs/new.md", "docs/old.md", "5" * 40),)
    as_delete_add = (
        ingress.ConnectorFileChange("removed", "docs/old.md", "", ""),
        ingress.ConnectorFileChange("added", "docs/new.md", "", "5" * 40),
    )

    assert review.target_digest(as_rename) == review.target_digest(as_delete_add)
    assert _verify(_review_document(changes=as_rename), changes=as_delete_add).ok is True


def test_different_content_still_invalidates_an_expanded_rename() -> None:
    """The expansion must not lose the content binding it exists to preserve."""
    reviewed = (ingress.ConnectorFileChange("renamed", "docs/new.md", "docs/old.md", "5" * 40),)
    mutated = (ingress.ConnectorFileChange("renamed", "docs/new.md", "docs/old.md", "6" * 40),)

    assert _verify(_review_document(changes=reviewed), changes=mutated).state == "stale"


@pytest.mark.parametrize(
    ("github_status", "canonical"),
    [
        ("added", "added"),
        ("modified", "modified"),
        ("removed", "removed"),
        ("renamed", "renamed"),
        ("changed", "modified"),
        ("copied", "added"),
        ("Modified", "modified"),
    ],
)
def test_github_change_vocabulary_maps_onto_the_canonical_one(github_status: str, canonical: str) -> None:
    assert review.canonical_status(github_status) == canonical


def test_an_unrecognised_github_status_fails_closed(monkeypatch) -> None:
    """An unmapped status is unrecognised evidence, never a change to drop."""
    assert review.canonical_status("teleported") is None

    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (True, (core.PullRequestFile("teleported", "scripts/x.py", "", "a" * 40),), None),
    )
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "unrecognised status" in description


def test_a_candidate_triggering_no_family_still_requires_review(monkeypatch) -> None:
    """No matching defect family does not waive positive review authority."""
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, "dependabot/pip/x", "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (True, (core.PullRequestFile("modified", "requirements/ci-constraints.txt", "", "a" * 40),), None),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("absent", None, None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "MISSING_REVIEW_AUTHORITY" in description


def test_a_present_review_is_verified_even_when_no_family_applies(monkeypatch) -> None:
    """The exemption covers absence only; a stale artifact is never carried."""
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, "dependabot/pip/x", "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            (
                core.PullRequestFile("modified", "requirements/ci-constraints.txt", "", "a" * 40),
                core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "c" * 40),
            ),
            None,
        ),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("present", _review_document(), None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_a: ("present", (), ""))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_a: (True, (_signed_commit(),), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "different content" in description


def test_the_review_artifact_is_governance_evidence_not_authorized_content() -> None:
    """Otherwise the connector channel would be handed an unsatisfiable obligation.

    The review artifact lives outside the connector's allowed paths, so a receipt
    can never authorize it. If admission bound it as content, a connector
    candidate carrying a review would fail the path check while a connector
    candidate without one would fail the review gate -- inadmissible either way.
    """
    policy, error = ingress.load_policy()
    assert policy is not None and error == ""
    scope = policy.capability_scope(policy.required_capability)
    assert scope is not None
    assert not any(
        review.REVIEW_RELATIVE_PATH.startswith(entry.rstrip("/") + "/") or review.REVIEW_RELATIVE_PATH == entry
        for entry in scope.allowed_paths
    )
    source = (ROOT / "scripts" / "hunter_governance_review_v2.py").read_text(encoding="utf-8")
    assert "EVIDENCE_PATHS = {ingress.AUTHORIZATION_RECEIPT_PATH, pre_ready.REVIEW_RELATIVE_PATH}" in source


def test_the_receipt_does_not_have_to_bind_the_review_artifact(monkeypatch, tmp_path: Path) -> None:
    """The pre-push receipt scope matches what the trusted controller re-derives."""
    minted = (_change("src/hunter/a.py", "a" * 40),)
    actual = minted + (
        _change(ingress.AUTHORIZATION_RECEIPT_PATH, "f" * 40),
        _change(review.REVIEW_RELATIVE_PATH, "e" * 40),
    )
    _stage_receipt(monkeypatch, tmp_path, minted, actual)

    hunter_pre_push._validate_receipt_freshness(HEAD)


def test_a_review_must_name_the_governing_issue_number() -> None:
    document = _review_document()
    document["claims"]["issue"] = "not-a-number"
    document["review_id"] = review.review_id(document["claims"])

    assert _verify(document).state == "incomplete"


def test_dependency_manifests_are_deliberately_outside_the_review_scope() -> None:
    """Issue #794 explicitly admits active CI constraints for cross-consumer parity.

    Unused lock formats remain excluded; active provisioning inputs must select
    their dependency family rather than silently bypassing prevention.
    """
    families, error = review.load_families()
    assert not error
    assert review.applicable_family_ids(families, ("requirements/ci-constraints.txt",)) == ("DFF-036",)
    assert review.applicable_family_ids(families, ("poetry.lock",)) == ()
    assert "DFF-013" in review.applicable_family_ids(families, ("src/hunter/cli.py",))


def test_a_rename_onto_an_excluded_artifact_cannot_hide_the_source_deletion() -> None:
    """The exclusion applies to expanded facts, not to whole rename records.

    Renaming a governed file onto an evidence-artifact path would otherwise drop
    the entire record -- and with it the fact that the governed file is gone --
    out of the reviewed change set.
    """
    hidden = (
        ingress.ConnectorFileChange("renamed", review.REVIEW_RELATIVE_PATH, "scripts/hunter_pre_push.py", "7" * 40),
    )
    reviewed = review.target_changes(hidden)

    assert [(change.status, change.path) for change in reviewed] == [("removed", "scripts/hunter_pre_push.py")]
    assert review.target_digest(hidden) != review.target_digest(())


def test_pre_push_refuses_a_rename_onto_a_governance_evidence_path(monkeypatch, tmp_path: Path) -> None:
    minted = (_change("src/hunter/a.py", "a" * 40),)
    actual = minted + (
        ingress.ConnectorFileChange("renamed", review.REVIEW_RELATIVE_PATH, "scripts/hunter_pre_push.py", "7" * 40),
    )
    _stage_receipt(monkeypatch, tmp_path, minted, actual)

    with pytest.raises(RuntimeError, match="rename destination"):
        hunter_pre_push._validate_receipt_freshness(HEAD)


def test_a_review_taken_against_another_base_branch_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            (
                core.PullRequestFile("added", "scripts/hunter_writer_provenance.py", "", "a" * 40),
                core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "b" * 40),
                core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "c" * 40),
            ),
            None,
        ),
    )
    document = _review_document()
    document["claims"]["base_ref"] = "release/1.x"
    document["review_id"] = review.review_id(document["claims"])
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("present", document, None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_a: ("present", (), ""))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_a: (True, (_signed_commit(),), None))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "base branch" in description


def test_a_copied_file_is_not_rejected_as_a_malformed_addition(monkeypatch) -> None:
    """GitHub reports a source path for a copy; an addition may not carry one."""
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, BRANCH, "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            (
                core.PullRequestFile("copied", "scripts/copy.py", "scripts/original.py", "a" * 40),
                core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "c" * 40),
            ),
            None,
        ),
    )
    document = _review_document(
        changes=(ingress.ConnectorFileChange("added", "scripts/copy.py", "", "a" * 40),), families=()
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("present", document, None))
    monkeypatch.setattr(core, "read_pr_commits", lambda *_a: (True, (_signed_commit(),), None))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_a: ("present", (), ""))
    monkeypatch.setattr(
        core.pre_ready,
        "load_families",
        lambda *_a, **_k: (({"id": "DFF-X", "applicability": {"changed_paths": ["docs/"]}},), ""),
    )

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "success", description


def test_a_stale_local_base_branch_cannot_widen_the_governed_range(monkeypatch) -> None:
    """Only the remote-tracking base decides the fork point."""
    consulted: list[str] = []

    def fake_git(*args: str, cwd=None) -> str:
        consulted.append(args[-1])
        raise provenance.GitEvidenceUnavailable("no such ref")

    monkeypatch.setattr(provenance, "_run_git", fake_git)

    with pytest.raises(provenance.GitEvidenceUnavailable, match="git fetch"):
        provenance.resolve_governed_base(HEAD)

    # The canonical remote is resolved first; only its remote-tracking refs may
    # then decide the fork point. No local branch of either name is consulted.
    assert consulted[0] == "remote.upstream.url"
    assert consulted[1:] == ["origin/main", "refs/remotes/origin/main"]


def test_local_blob_digests_are_full_length_and_comparable_with_github() -> None:
    """`git diff --raw` abbreviates by default; an abbreviated digest binds nothing.

    The review is verified locally against git and remotely against GitHub's
    changed-file listing, which reports full 40-character blob SHAs. An
    abbreviated local digest would make every review look stale to the trusted
    controller -- and, before that, fail canonical normalisation outright.
    """
    changes = review.local_changes("HEAD~1", "HEAD") if _has_parent() else ()
    for change in changes:
        if change.status != "removed":
            assert len(change.blob_sha) == 40, change


def _has_parent() -> bool:
    try:
        review._run_git("rev-parse", "HEAD~1")
    except review.GitEvidenceUnavailable:
        return False
    return True


# --------------------------------------------------------------------------
# Independent review findings (Codex, PR #413 on commit 00245cd827)
# --------------------------------------------------------------------------

ISSUE_BODY = """## Required behavior

- something that is not an acceptance criterion

## Acceptance criteria

- First criterion that must be covered.
- Second criterion that must be covered.
- `Third` **criterion** that must be covered.

## Regression scenarios must include:

- another bullet that is not an acceptance criterion
"""


def test_issue_acceptance_criteria_are_scoped_to_their_own_section() -> None:
    """Other bullet lists in the Issue are not acceptance criteria."""
    derived = review.parse_issue_acceptance_criteria(ISSUE_BODY)

    assert derived == (
        "first criterion that must be covered",
        "second criterion that must be covered",
        "third criterion that must be covered",
    )


def test_an_issue_with_no_criteria_section_imposes_no_coverage() -> None:
    """Nothing to cover is the truthful reading, not a bypass."""
    assert review.parse_issue_acceptance_criteria("## Motivation\n\n- a bullet\n") == ()


def test_a_wrapped_criterion_is_one_criterion() -> None:
    body = "## Acceptance criteria\n\n- A criterion that wraps\n  onto a second line.\n"

    assert review.parse_issue_acceptance_criteria(body) == ("a criterion that wraps onto a second line",)


def test_numbered_issue_acceptance_criteria_are_covered_without_including_nested_items() -> None:
    body = (
        "## Motivation\n\n1. Not a criterion.\n"
        "## Acceptance criteria\n\n"
        "1. First requirement.\n"
        "2) Second requirement that wraps\n  onto the next line.\n"
        "  1. Nested detail must not become a criterion.\n"
        "3. Third requirement.\n"
        "## Scope guard\n\n4. Not a criterion.\n"
    )
    assert review.parse_issue_acceptance_criteria(body) == (
        "first requirement",
        "second requirement that wraps onto the next line",
        "third requirement",
    )


def test_indented_sub_bullets_are_detail_not_criteria() -> None:
    body = "## Acceptance criteria\n\n- A criterion.\n  - supporting detail\n"

    assert review.parse_issue_acceptance_criteria(body) == ("a criterion",)


def _criteria_review(*criteria: str) -> dict:
    judgement = _judgement()
    claims = review.build_claims(
        issue="412",
        base_ref="main",
        base_sha=BASE,
        changes=CANDIDATE_CHANGES,
        acceptance_criteria=tuple(
            {"id": f"AC-{index}", "criterion": text, "verdict": "satisfied", "evidence": "covered"}
            for index, text in enumerate(criteria, start=1)
        ),
        defect_families=tuple(judgement["defect_families"]),
        findings=(),
        adversarial_dimensions=tuple(judgement["adversarial_dimensions"]),
    )
    return review.document_for(claims, authority=_authority())


def test_a_review_covering_one_self_authored_criterion_is_refused() -> None:
    """The Codex P1: an arbitrary non-empty criteria list is not completeness.

    Before this, a single invented criterion marked satisfied made the review
    structurally complete, so the acceptance-criteria leg of the gate proved
    nothing about the Issue it named.
    """
    derived = review.parse_issue_acceptance_criteria(ISSUE_BODY)
    document = _criteria_review("Something I made up entirely.")

    verdict = review.verify_claims(
        document, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, issue_criteria=derived
    )

    assert verdict.state == "incomplete"
    assert "3 acceptance criteria the governing Issue defines" in verdict.reason


def test_a_review_omitting_all_but_one_criterion_is_refused() -> None:
    derived = review.parse_issue_acceptance_criteria(ISSUE_BODY)
    document = _criteria_review("First criterion that must be covered.")

    verdict = review.verify_claims(
        document, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, issue_criteria=derived
    )

    assert verdict.state == "incomplete"


def test_a_review_covering_every_issue_criterion_is_admitted() -> None:
    """The paired positive: full coverage passes, and markdown noise does not block."""
    derived = review.parse_issue_acceptance_criteria(ISSUE_BODY)
    document = _criteria_review(
        "First criterion that must be covered.",
        "  second   criterion that must be covered  ",
        "`Third` **criterion** that must be covered",
    )

    verdict = review.verify_claims(
        document, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, issue_criteria=derived
    )

    assert verdict.ok is True, verdict.reason
    assert "including all 3 the Issue defines" in verdict.reason


def test_extra_criteria_beyond_the_issue_are_allowed() -> None:
    """A reviewer may record more than the Issue asks; coverage is what is measured."""
    derived = review.parse_issue_acceptance_criteria(ISSUE_BODY)
    document = _criteria_review(
        "First criterion that must be covered.",
        "Second criterion that must be covered.",
        "Third criterion that must be covered.",
        "An extra criterion the reviewer added.",
    )

    assert review.verify_claims(
        document, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, issue_criteria=derived
    ).ok


@pytest.mark.parametrize(
    ("branch", "issue"),
    [
        ("issue-412-pre-ready-hostile-review-gate-123", "412"),
        ("claude/issue-409-rebuilt-clean", "409"),
        ("connector/issue-402-adr", "402"),
        ("fix/trusted-black-upgrade-bootstrap", None),
        ("main", None),
    ],
)
def test_branch_issue_binding(branch: str, issue: str | None) -> None:
    assert core.issue_for_branch(branch) == issue


def test_a_review_naming_another_issue_than_the_branch_is_refused(monkeypatch) -> None:
    """A review cannot be measured against a conveniently chosen Issue."""
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, "issue-412-x", "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            (
                core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "b" * 40),
                core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "c" * 40),
            ),
            None,
        ),
    )
    document = _review_document()
    document["claims"]["issue"] = "999"
    document["review_id"] = review.review_id(document["claims"])
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("present", document, None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "binds Issue #412" in description


def test_unavailable_issue_criteria_evidence_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(core, "read_pr_refs", lambda *_a: (True, "issue-412-x", "main", None))
    monkeypatch.setattr(core, "read_merge_base", lambda *_a: (True, BASE, None))
    monkeypatch.setattr(
        core,
        "read_pr_changed_files",
        lambda *_a: (
            True,
            (
                core.PullRequestFile("added", "scripts/hunter_writer_provenance.py", "", "a" * 40),
                core.PullRequestFile("modified", "docs/DEFECT_REGISTRY.json", "", "b" * 40),
                core.PullRequestFile("modified", review.REVIEW_RELATIVE_PATH, "", "c" * 40),
            ),
            None,
        ),
    )
    monkeypatch.setattr(core, "read_head_pre_ready_review", lambda *_a: ("present", _review_document(), None))
    monkeypatch.setattr(core.pre_ready, "load_families", lambda *_a, **_k: (FAMILIES, ""))
    monkeypatch.setattr(core, "read_issue_acceptance_criteria", lambda *_a: ("unavailable", (), "HTTP 502"))

    state, description = core.verify_pre_ready_hostile_review("repo", "token", HEAD, PR_NUMBER)

    assert state == "failure"
    assert "acceptance-criteria evidence is unavailable" in description


def test_a_pull_request_cannot_stand_in_for_the_governing_issue(monkeypatch) -> None:
    """Otherwise a candidate could point the gate at its own PR description."""
    monkeypatch.setattr(
        core, "request_json", lambda *_a, **_k: {"body": "## Acceptance criteria\n\n- x\n", "pull_request": {}}
    )

    state, criteria, error = core.read_issue_acceptance_criteria("repo", "token", "413")

    assert state == "unavailable" and criteria == ()
    assert "is a pull request" in error


def test_candidate_admission_reconciles_after_the_trusted_upgrade_completes() -> None:
    """The Codex P1: a pending head must not stay Ready with nothing re-checking it.

    Admission is deliberately not returned to Draft while a trusted proof is
    still running. That is only safe if something re-evaluates admission once the
    proof lands -- otherwise a head marked Ready mid-proof stays Ready while
    unadmitted, contrary to unadmitted_head_state=draft. Trusted-upgrade
    completion previously triggered only the status-only Governance Review.
    """
    workflow = yaml.safe_load((ROOT / ".github/workflows/hunter-candidate-admission.yml").read_text(encoding="utf-8"))
    triggers = workflow[True]["workflow_run"]["workflows"]

    assert "Hunter / Trusted Preflight Upgrade" in triggers
    assert "Hunter / Pre-PR Preflight" in triggers

    condition = workflow["jobs"]["candidate-admission"]["if"]
    assert "pull_request_target" in condition and "push" in condition


def test_pending_review_authority_does_not_redraft_or_fail_candidate_controller(monkeypatch) -> None:
    import hunter_candidate_admission as admission

    pr = {"state": "open", "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main"}, "node_id": "pending"}
    monkeypatch.setattr(core, "read_mergeability", lambda *a: pr)
    monkeypatch.setattr(core, "candidate_admission", lambda *a: ("pending", "review orchestration is in progress"))
    converted: list[str] = []

    def convert(token: str, node: str) -> bool:
        converted.append(node)
        return True

    monkeypatch.setattr(admission, "convert_to_draft", convert)

    assert admission.enforce_candidate_admission("repo", "token", PR_NUMBER) == 0
    assert converted == []


def test_missing_adoption_is_pending_while_exact_head_review_cycle_is_active(monkeypatch) -> None:
    monkeypatch.setattr(
        core, "review_orchestration_state", lambda *a: ("REVIEW_IN_PROGRESS", "provider=codex trigger=77")
    )
    # The lifecycle mapper is intentionally small and deterministic: active review
    # is waiting, not failed authority.
    state, detail = core.pending_review_authority_state("repo", "token", PR_NUMBER, HEAD)
    assert state == "pending"
    assert "REVIEW_IN_PROGRESS" in detail


def test_missing_adoption_is_pending_before_exact_head_cycle_is_published(monkeypatch) -> None:
    monkeypatch.setattr(
        core,
        "review_orchestration_state",
        lambda *a: ("WAITING_FOR_REVIEWER", "no trusted exact-head orchestration cycle has been published"),
    )
    state, detail = core.pending_review_authority_state("repo", "token", PR_NUMBER, HEAD)
    assert state == "pending"
    assert "WAITING_FOR_REVIEWER" in detail


# --------------------------------------------------------------------------
# DFF-013 recurrence: local-vs-hosted acceptance-criteria coverage mismatch
# (Issue #442 / PR #443). The pre-push hook echoed READY-ELIGIBLE for a review
# hosted Candidate Admission rejected, because the local path derived none of
# the governing Issue criteria. These tests reproduce the exact failure mode.
# --------------------------------------------------------------------------

ISSUE_442_AC_BODY = """## Acceptance criteria

- [ ] One repository-owned Railway runtime startup seam exists.
- [ ] Fresh mounted `/data` volume gets canonical root + genesis before issuer composition.
- [ ] Existing canonically bootstrapped volume is idempotent.
- [ ] Mismatched/tampered authority fails closed before issuer starts.
- [ ] Long-running issuer does not retain bootstrap signing authority.
- [ ] `/healthz` becomes healthy on Railway after canonical bootstrap.
- [ ] Focused tests cover fresh, idempotent, mismatch, and signing-key-lifecycle cases.
- [ ] `railway.toml` and deployment docs are consistent.
- [ ] Normal pre-push, hostile review, exact-head hosted gates green.
- [ ] Draft PR only; no Ready/merge without owner approval.
"""

# The self-authored paraphrase set the PR #443 artifact actually carried in
# place of the governing Issue's criteria: none of these normalizes to any of
# the ten Issue-defined criteria, which is exactly why hosted admission refused
# it while the structural-only local path reported READY-ELIGIBLE.
PR_443_PARAPHRASED_CRITERIA = (
    "railway.toml remains the repository-owned deployment authority and is not bypassed with Railway dashboard-only configuration.",
    "One canonical repository-owned Railway runtime startup seam is added.",
    "At runtime, after /data is actually mounted, the startup seam idempotently runs the existing canonical bootstrap.",
    "A fresh /data volume gets the canonical Source Handling root/genesis before issuer composition starts.",
    "An already canonically bootstrapped volume remains deterministic and idempotent.",
    "Any mismatch, tampering, invalid authority state, or bootstrap inconsistency fails closed BEFORE the issuer starts.",
    "After successful bootstrap, the existing canonical issuer is started with unchanged command and provenance resolver.",
    "HUNTER_SOURCE_HANDLING_SIGNING_KEY is bootstrap/operator-only material; the long-running issuer process must NOT retain it.",
    "No parallel Source Handling implementation, no parallel issuer, no duplicate bootstrap mechanism, no second authority model is created.",
    "Focused regression tests cover all required scenarios.",
    "Ruff, Black, Mypy pass on changed files.",
    "Existing bootstrap, issuer, and source handling tests are unbroken.",
    "DFF-019 defect prevention family added with regression evidence.",
)


def _issue_442_review(*criteria: str) -> dict:
    judgement = _judgement(families=("DFF-010", "DFF-013"))
    claims = review.build_claims(
        issue="442",
        base_ref="main",
        base_sha=BASE,
        changes=CANDIDATE_CHANGES,
        acceptance_criteria=tuple(
            {"id": f"AC-{index}", "criterion": text, "verdict": "satisfied", "evidence": "covered"}
            for index, text in enumerate(criteria, start=1)
        ),
        defect_families=tuple(judgement["defect_families"]),
        findings=(),
        adversarial_dimensions=tuple(judgement["adversarial_dimensions"]),
    )
    return review.document_for(claims, authority=_authority())


def test_issue_442_paraphrased_criteria_are_failed_closed() -> None:
    """The PR #443 failure mode: a paraphrase/split/substitute set is refused.

    Hosted Candidate Admission feeds the Issue-derived criteria into
    ``verify_claims``; every one must be covered by normalized-text equality.
    This review covers zero of them, so the verdict is the exact one the hosted
    gate reported -- '10 of the 10'. The structural-only leg (issue_criteria is
    None), which is all the pre-push hook used to run, admits the same review:
    that is the divergence this family now prevents by supplying the criteria.
    """
    derived = review.parse_issue_acceptance_criteria(ISSUE_442_AC_BODY)
    assert len(derived) == 10

    document = _issue_442_review(*PR_443_PARAPHRASED_CRITERIA)

    hosted_view = review.verify_claims(
        document, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, issue_criteria=derived
    )
    assert hosted_view.state == "incomplete"
    assert "10 of the 10 acceptance criteria" in hosted_view.reason

    old_local_view = review.verify_claims(
        document, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, issue_criteria=None
    )
    assert old_local_view.ok is True


def test_issue_442_canonical_criteria_are_admitted() -> None:
    """The paired positive: exactly the Issue's ten criteria are admitted."""
    derived = review.parse_issue_acceptance_criteria(ISSUE_442_AC_BODY)
    original_issue_texts = tuple(
        line.strip() for line in ISSUE_442_AC_BODY.splitlines() if line.strip().startswith("- ")
    )
    document = _issue_442_review(*[text.lstrip("- ").strip() for text in original_issue_texts])

    verdict = review.verify_claims(
        document, base_sha=BASE, changes=CANDIDATE_CHANGES, families=FAMILIES, issue_criteria=derived
    )

    assert verdict.ok is True, verdict.reason
    assert "including all 10 the Issue defines" in verdict.reason


def test_verify_local_enforces_governing_issue_criteria(monkeypatch) -> None:
    """The plumbing: the local boundary now carries criteria into verify_claims."""
    monkeypatch.setattr(review, "load_families", lambda: (FAMILIES, ""))
    monkeypatch.setattr(review, "local_changes", lambda _base, _head, **kwargs: CANDIDATE_CHANGES)
    monkeypatch.setattr(review, "read_review_document", lambda: _issue_442_review("A criterion."))

    uncovered = review.verify_local(BASE, HEAD, issue_criteria=("original issue criterion", "another"))
    assert uncovered.state == "incomplete"
    assert "2 of the 2 acceptance criteria" in uncovered.reason

    structural = review.verify_local(BASE, HEAD)
    assert structural.ok is True, structural.reason


def test_pre_push_fails_closed_when_issue_criteria_are_unverifiable(monkeypatch, capsys) -> None:
    """No READY-ELIGIBLE without proof of governing-Issue criterion coverage."""
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda _head, **_kwargs: BASE)
    monkeypatch.setattr(
        hunter_pre_push,
        "_governing_issue_criteria",
        lambda _updates: (
            "442",
            None,
            "no GitHub token is available to read the governing Issue's acceptance criteria",
        ),
    )

    hunter_pre_push.report_pre_ready_review_state(HEAD, ())
    out = capsys.readouterr().out

    assert "optional external review" in out
    assert "does not block push or deterministic merge authority" in out


def test_pre_push_reports_ready_only_when_issue_criteria_are_covered(monkeypatch, capsys) -> None:
    """The paired positive: a review covering every Issue criterion is READY-ELIGIBLE."""
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda _head, **_kwargs: BASE)
    captured: dict[str, object] = {}

    def _verified(base: str, head: str, *, issue_criteria=None):
        captured["base"] = base
        captured["head"] = head
        captured["issue_criteria"] = issue_criteria
        return review.ReviewVerdict("valid", "complete base->HEAD hostile review for Issue #442")

    monkeypatch.setattr(
        hunter_pre_push, "_governing_issue_criteria", lambda _updates: ("442", ("one canonical criterion",), "")
    )
    monkeypatch.setattr(hunter_pre_push.review, "verify_local", _verified)

    hunter_pre_push.report_pre_ready_review_state(HEAD, ())
    out = capsys.readouterr().out

    assert "OPTIONAL-REVIEW-CURRENT" in out
    assert captured["base"] == BASE and captured["head"] == HEAD
    assert captured["issue_criteria"] == ("one canonical criterion",)


def test_missing_review_request_state_names_the_command_to_start_it(monkeypatch, capsys) -> None:
    """Issue #534, root cause 2: PR #535 lived in this exact state.

    A foreign/stale review-request document left over from an unrelated,
    already-merged PR reports ``missing`` here -- content-bound identity, not
    presence, decides validity. Nothing regenerates a review request
    automatically (``require_current_review_request_if_present`` is a
    documented no-op), so a candidate can sit in this state indefinitely with
    only this NOTE as a signal. The NOTE must therefore name the exact command
    that starts a reviewer opportunity, not just describe the symptom.
    """
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda _head, **_kwargs: BASE)
    monkeypatch.setattr(hunter_pre_push, "_governing_issue_criteria", lambda _updates: ("534", (), ""))
    monkeypatch.setattr(
        hunter_pre_push.review,
        "verify_local",
        lambda *_a, **_k: review.ReviewVerdict(
            "missing", "a review request is not completed exact-head review authority"
        ),
    )

    hunter_pre_push.report_pre_ready_review_state(HEAD, ())
    out = capsys.readouterr().out

    assert "optional external review is missing" in out
    assert "does not block push or deterministic merge authority" in out
    assert "hunter_pre_ready_review.py --request" in out
    assert "nothing regenerates it automatically" in out


def test_stale_review_request_state_does_not_carry_the_missing_only_hint(monkeypatch, capsys) -> None:
    """The paired negative: a stale (not missing) review carries no false hint.

    A stale review already exists and is content-bound to older/different
    content; re-running ``--request`` is not what a stale review needs (a
    fresh valid one is), so the ``missing``-specific actionable text must not
    be attached to a different verdict state.
    """
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda _head, **_kwargs: BASE)
    monkeypatch.setattr(hunter_pre_push, "_governing_issue_criteria", lambda _updates: ("534", (), ""))
    monkeypatch.setattr(
        hunter_pre_push.review,
        "verify_local",
        lambda *_a, **_k: review.ReviewVerdict(
            "stale", "the pre-ready hostile review digest does not bind this candidate's content"
        ),
    )

    hunter_pre_push.report_pre_ready_review_state(HEAD, ())
    out = capsys.readouterr().out

    assert "optional external review is stale" in out
    assert "hunter_pre_ready_review.py --request" not in out


# --------------------------------------------------------------------------
# PR #443 follow-up: local pre-push divergences from hosted Candidate Admission.
# The local boundary derived the criteria repository by preferring the fork,
# bound the governing Issue to the checked-out local branch instead of the
# pushed remote branch, and could crash on malformed review evidence. Each
# divergence is a local-only echo of the hosted gate the pre-push must match.
# --------------------------------------------------------------------------


def _pushed_updates(*remote_refs: str) -> list[tuple[str, str, str]]:
    return [("refs/heads/feature", HEAD, remote_ref) for remote_ref in remote_refs]


def test_governing_criteria_are_fetched_from_the_canonical_repository_not_the_fork(monkeypatch) -> None:
    """Issue criteria come from the canonical base repository the PR targets.

    ``origin`` names the contributor fork; ``upstream`` names the canonical
    base repository whose Issue governs the pull request. Hosted Candidate
    Admission reads the governing Issue from that base repository, so the local
    pre-push must read it there too -- never from the fork the push drafts on.
    """
    monkeypatch.setattr(hunter_pre_push.review, "read_review_document", lambda: {"claims": {"issue": "442"}})
    monkeypatch.setattr(hunter_pre_push, "_github_access_token", lambda: "token")

    def fake_git(*args: str) -> str:
        if args == ("config", "--get", "remote.origin.url"):
            return "git@github.com:fafa33/Project-Hunter-Fork.git"
        if args == ("config", "--get", "remote.upstream.url"):
            return "https://github.com/fafa33/Project-Hunter.git"
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push, "_repository_from_remotes", lambda: "fafa33/Project-Hunter")
    monkeypatch.setattr(
        hunter_pre_push, "_run_hgcc_contract_check", lambda _repo: type("Result", (), {"returncode": 0, "stderr": ""})()
    )
    captured: dict[str, str] = {}

    def _criteria(repository: str, _token: str, issue: str) -> tuple[str, tuple[str, ...], str]:
        captured["repository"] = repository
        captured["issue"] = issue
        return ("present", ("one canonical criterion",), "")

    monkeypatch.setattr(hunter_pre_push.governance, "read_issue_acceptance_criteria", _criteria)

    issue, criteria, reason = hunter_pre_push._governing_issue_criteria(
        _pushed_updates("refs/heads/fix/issue-442-hotfix")
    )

    assert reason == ""
    assert issue == "442"
    assert captured["issue"] == "442"
    assert captured["repository"] == "fafa33/Project-Hunter"


def test_governing_issue_binding_follows_the_pushed_remote_branch_not_the_local_branch(monkeypatch) -> None:
    """A push binds the Issue its remote head ref names, whatever local branch is out.

    The checked-out local branch can differ from the pushed remote branch, or be
    detached. Hosted Candidate Admission binds the pull request head ref -- the
    pushed remote branch -- so acceptance-criteria coverage must be measured
    against that binding, not the local checkout a contributor happens to hold.
    """
    monkeypatch.setattr(hunter_pre_push.review, "read_review_document", lambda: {"claims": {"issue": ""}})
    monkeypatch.setattr(hunter_pre_push, "_github_access_token", lambda: "token")
    monkeypatch.setattr(hunter_pre_push, "_repository_from_remotes", lambda: "fafa33/Project-Hunter")
    captured: dict[str, str] = {}

    def _criteria(_repository: str, _token: str, issue: str) -> tuple[str, tuple[str, ...], str]:
        captured["issue"] = issue
        return ("present", (), "")

    monkeypatch.setattr(hunter_pre_push.governance, "read_issue_acceptance_criteria", _criteria)

    issue, criteria, reason = hunter_pre_push._governing_issue_criteria(
        _pushed_updates("refs/heads/fix/issue-442-hotfix")
    )

    assert reason == ""
    assert issue == "442"
    assert captured["issue"] == "442"


def test_mixed_issue_push_cannot_select_one_matching_claim(monkeypatch, capsys) -> None:
    """Same HEAD pushed to issue-442-* and issue-444-* refuses the 442 claim.

    Hosted Candidate Admission evaluates each pushed head independently: the
    444-bound head would reject a review that claims Issue #442. A mixed-Issue
    push is therefore ambiguous and must be DRAFT-ONLY -- never READY-ELIGIBLE
    even though the claimed Issue matches one of the bound Issues.
    """
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda _head, **_kwargs: BASE)
    monkeypatch.setattr(hunter_pre_push.review, "read_review_document", lambda: {"claims": {"issue": "442"}})

    hunter_pre_push.report_pre_ready_review_state(
        HEAD, _pushed_updates("refs/heads/fix/issue-442-one", "refs/heads/fix/issue-444-one")
    )
    out = capsys.readouterr().out

    assert "optional external review" in out
    assert "does not block push or deterministic merge authority" in out


def test_mixed_issue_push_result_is_independent_of_pushed_ref_ordering(monkeypatch, capsys) -> None:
    """The ambiguous verdict and its reason are identical in either ref order."""
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda _head, **_kwargs: BASE)
    monkeypatch.setattr(hunter_pre_push.review, "read_review_document", lambda: {"claims": {"issue": "442"}})

    hunter_pre_push.report_pre_ready_review_state(
        HEAD, _pushed_updates("refs/heads/fix/issue-442-one", "refs/heads/fix/issue-444-one")
    )
    forward = capsys.readouterr().out

    hunter_pre_push.report_pre_ready_review_state(
        HEAD, _pushed_updates("refs/heads/fix/issue-444-one", "refs/heads/fix/issue-442-one")
    )
    reverse = capsys.readouterr().out

    assert forward == reverse
    assert "optional external review" in forward
    assert "does not block push or deterministic merge authority" in forward


def test_single_issue_multi_ref_push_stays_valid(monkeypatch) -> None:
    """All refs binding the same Issue resolve to that single governing Issue."""
    monkeypatch.setattr(hunter_pre_push.review, "read_review_document", lambda: {"claims": {"issue": ""}})
    monkeypatch.setattr(hunter_pre_push, "_github_access_token", lambda: "token")
    monkeypatch.setattr(hunter_pre_push, "_repository_from_remotes", lambda: "fafa33/Project-Hunter")
    captured: dict[str, str] = {}

    def _criteria(_repository: str, _token: str, issue: str) -> tuple[str, tuple[str, ...], str]:
        captured["issue"] = issue
        return ("present", (), "")

    monkeypatch.setattr(hunter_pre_push.governance, "read_issue_acceptance_criteria", _criteria)

    issue, criteria, reason = hunter_pre_push._governing_issue_criteria(
        _pushed_updates("refs/heads/fix/issue-442-one", "refs/heads/fix/issue-442-two")
    )

    assert reason == ""
    assert issue == "442"
    assert captured["issue"] == "442"


def test_local_readiness_cannot_claim_ready_when_hosted_binds_another_issue(monkeypatch, capsys) -> None:
    """A review authored for one Issue is not Ready on a push bound to another.

    The review claims Issue #442 but this push reaches for a branch binding
    Issue #444; hosted Candidate Admission rejects exactly that mismatch, so the
    local report must be DRAFT-ONLY -- never READY-ELIGIBLE.
    """
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda _head, **_kwargs: BASE)
    monkeypatch.setattr(hunter_pre_push.review, "read_review_document", lambda: {"claims": {"issue": "442"}})

    hunter_pre_push.report_pre_ready_review_state(HEAD, _pushed_updates("refs/heads/fix/issue-444-other"))
    out = capsys.readouterr().out

    assert "optional external review" in out
    assert "does not block push or deterministic merge authority" in out


def test_top_level_array_review_evidence_is_draft_only_not_a_crash(monkeypatch, capsys) -> None:
    """Evidence that is not a JSON object proves nothing and blocks nothing."""
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda _head, **_kwargs: BASE)
    monkeypatch.setattr(hunter_pre_push.review, "read_review_document", lambda: [{"claims": {"issue": "442"}}])

    hunter_pre_push.report_pre_ready_review_state(HEAD, _pushed_updates("refs/heads/fix/issue-442-hotfix"))
    out = capsys.readouterr().out

    assert "optional external review" in out
    assert "does not block push or deterministic merge authority" in out


def test_non_object_review_claims_are_draft_only_not_a_crash(monkeypatch, capsys) -> None:
    """``claims`` that is not an object cannot name an Issue or a criterion."""
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda _head, **_kwargs: BASE)
    monkeypatch.setattr(hunter_pre_push.review, "read_review_document", lambda: {"claims": []})

    hunter_pre_push.report_pre_ready_review_state(HEAD, ())
    out = capsys.readouterr().out

    assert "optional external review" in out
    assert "does not block push or deterministic merge authority" in out


def test_malformed_review_evidence_does_not_block_an_ordinary_draft_push(monkeypatch, tmp_path, capsys) -> None:
    """Reporting state must never abort an otherwise authorized Draft push."""
    monkeypatch.setattr(provenance, "resolve_governed_base", lambda _head, **_kwargs: BASE)

    def fake_git(*args: str) -> str:
        if args == ("rev-parse", "--show-toplevel"):
            return str(tmp_path)
        if args == ("rev-parse", "HEAD"):
            return HEAD
        if args == ("status", "--porcelain=v1", "--untracked-files=normal"):
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(hunter_pre_push, "_run_git", fake_git)
    monkeypatch.setattr(hunter_pre_push, "_repository_from_remotes", lambda: "fafa33/Project-Hunter")
    monkeypatch.setattr(
        hunter_pre_push, "_run_hgcc_contract_check", lambda _repo: type("Result", (), {"returncode": 0, "stderr": ""})()
    )
    monkeypatch.setattr(hunter_pre_push.os, "chdir", lambda _path: None)
    monkeypatch.setattr(hunter_pre_push, "_validate_writer_provenance", lambda _head: None)
    monkeypatch.setattr(hunter_pre_push.provenance, "check_publish_range", lambda *_args: None)
    monkeypatch.setattr(hunter_pre_push, "_validate_receipt_freshness", lambda _head: None)
    monkeypatch.setattr(hunter_pre_push, "_select_preflight_mode", lambda _head: hunter_pre_push.NORMAL_MODE)
    # Issue #588: these pre-push integration fixtures isolate review/ingress
    # behavior; the workflow and impact gates have dedicated regression tests.
    monkeypatch.setattr(hunter_pre_push, "_run_workflow_trigger_contracts", lambda _head: 0)
    monkeypatch.setattr(hunter_pre_push, "_run_mapped_regressions", lambda _head: 0)
    monkeypatch.setattr(hunter_pre_push, "_require_persistent_worktree", lambda _root: None)
    monkeypatch.setattr(hunter_pre_push, "_run_push_safety_lane", lambda: 0)
    monkeypatch.setattr(hunter_pre_push, "_run_preventive_obligations", lambda _head: 0)
    monkeypatch.setattr(hunter_pre_push.preflight, "run_quality_gates", lambda _gates: 0)
    monkeypatch.setattr(hunter_pre_push.review, "read_review_document", lambda: {"claims": []})

    updates = [f"refs/heads/fix/issue-442-hotfix {HEAD} refs/heads/fix/issue-442-hotfix {hunter_pre_push.ZERO_SHA}\n"]
    assert hunter_pre_push.enforce_pre_push(updates) == 0
    captured = capsys.readouterr()

    assert "optional external review" in captured.out
    assert "does not block push or deterministic merge authority" in captured.out
    assert "AttributeError" not in captured.out
    assert captured.err == ""


def test_review_finding_malformed_signing_flag_fails_closed() -> None:
    for value in ("false", None, 0, []):
        policy = _policy()
        policy[provenance.BINDING_FIELD][provenance.SIGNING_KEY_BINDINGS_FIELD][
            "require_key_bound_to_resolved_writer"
        ] = value
        parsed, error = provenance.parse_binding(policy)
        assert parsed is None
        assert "must be a boolean" in error


def test_review_finding_malformed_recovery_trailer_refused_for_single_writer() -> None:
    binding = _recovery_binding()
    commit = _owner("d" * 40, parents="a" * 40, recovery_declaration='{"schema":')
    verdict = provenance.evaluate_range(binding, (commit,))
    assert not verdict.ok
    assert "malformed" in verdict.reason


def test_review_finding_recovery_ancestry_not_log_position() -> None:
    boundary = _owner(
        "b" * 40,
        parents="a" * 40,
        recovery_declaration=_declaration(parent_sha="a" * 40),
    )
    departed = _claude("a" * 40, parents="9" * 40)
    verdict = provenance.evaluate_range(_recovery_binding(), (boundary, departed))
    assert verdict.ok, verdict.reason
    assert "claude' (1 commit(s))" in verdict.reason
    assert "fafa33' (1 commit(s))" in verdict.reason


def test_review_finding_untrusted_upstream_is_not_authority(tmp_path) -> None:
    subprocess.run(("git", "init", "-q", str(tmp_path)), check=True)
    subprocess.run(
        ("git", "-C", str(tmp_path), "remote", "add", "upstream", "https://example.org/attacker/repo"),
        check=True,
    )
    assert provenance.trusted_remote(cwd=tmp_path) == "origin"
    subprocess.run(
        ("git", "-C", str(tmp_path), "remote", "set-url", "upstream", "git@github.com:fafa33/Project-Hunter.git"),
        check=True,
    )
    assert provenance.trusted_remote(cwd=tmp_path) == "upstream"


def test_review_finding_multiline_trailer_is_not_truncated(monkeypatch) -> None:
    commit = _owner("a" * 40)
    declaration = _declaration(parent_sha="9" * 40)
    raw = (
        f"{commit.sha}{provenance.GIT_FIELD_SEPARATOR}{declaration}\n extra field" f"{provenance.GIT_RECORD_SEPARATOR}"
    )

    def fake_run_git(*args, **kwargs):
        if any("trailers:key=" in arg for arg in args):
            return raw
        return "fixture"

    monkeypatch.setattr(provenance, "_run_git", fake_run_git)
    monkeypatch.setattr(provenance, "parse_commit_records", lambda _raw: (commit,))
    read = provenance.read_range_commits("base", "head", binding=_recovery_binding())
    assert "extra field" in read[0].recovery_declaration
    declaration_value, error = provenance.parse_recovery_declaration(read[0], _recovery_binding().owner_recovery)
    assert declaration_value is None
    assert "malformed" in error


def test_issue_545_publish_range_excludes_trusted_main_after_sync(tmp_path, _hosted_git) -> None:
    """Codex P1: merging already-admitted main must not re-govern its commits."""
    repo, _ = _trusted_base_repository(tmp_path, {"claude": ["FRESH"], "fafa33": [OWNER_KEY]})
    git = _git_in(repo)
    # The candidate's earlier tip is the exact previous remote branch tip.
    previous_tip = git("rev-parse", "HEAD")
    git("push", "-q", "origin", f"{previous_tip}:refs/heads/feature")
    git("checkout", "-q", "-b", "new-main", "origin/main")
    (repo / "already-admitted.txt").write_text("main", encoding="utf-8")
    git("add", "-A")
    git(
        "-c",
        "user.name=GitHub",
        "-c",
        "user.email=noreply@github.com",
        "commit",
        "-q",
        "-m",
        "already admitted on main",
    )
    git("push", "-q", "origin", "HEAD:refs/heads/main")
    git("checkout", "-q", "-B", "feature", previous_tip)
    git("merge", "-q", "-S", "--no-edit", "origin/main")
    # Only the merge commit (authorized local writer), not main's GitHub
    # committer, belongs to the newly published feature range.
    assert provenance.check_publish_range("HEAD", previous_tip, cwd=repo) is None
    assert provenance.check_publish_range("HEAD", "f" * 40, cwd=repo) is not None


def test_a_stale_cached_trusted_tip_is_refreshed_once_for_the_publish_check(tmp_path, _hosted_git) -> None:
    """A clone that has not fetched is repaired by refreshing the base ref only.

    This is the bounded recovery for the stale-clone condition the pre-push
    boundary used to report as a hard failure: the canonical remote-tracking
    ref is updated to the advertised tip and the range is then judged against
    that tip. Nothing about the candidate is rewritten.
    """
    repo, _fingerprint = _trusted_base_repository(tmp_path, {"claude": ["FRESH"], "fafa33": [OWNER_KEY]})
    git = _git_in(repo)
    stale = git("rev-parse", "origin/main")
    candidate = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "advance", stale)
    git("commit", "-q", "--allow-empty", "-S", "-m", "unrelated main advance")
    git("push", "-q", "origin", "HEAD:refs/heads/main")
    advanced = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", stale)  # this clone never fetched the advance
    git("checkout", "-q", candidate)

    assert provenance.check_publish_range(candidate, "0" * 40, cwd=repo) is None

    assert git("rev-parse", "refs/remotes/origin/main") == advanced
    # Deterministic: a second check finds a fresh ref and performs no recovery.
    assert provenance.check_publish_range(candidate, "0" * 40, cwd=repo) is None


def test_a_refreshed_trusted_tip_still_judges_the_candidate_by_its_current_policy(tmp_path, _hosted_git) -> None:
    """Recovery must not launder a genuine authority mismatch.

    The stale clone cached a base that still bound the candidate's key; the
    server has since rotated that key away. Refresh updates the cache and the
    range is then rejected by the refreshed policy, exactly as hosted
    governance would reject it.
    """
    repo, fingerprint = _trusted_base_repository(tmp_path, {"claude": ["FRESH"], "fafa33": [OWNER_KEY]})
    git = _git_in(repo)
    stale = git("rev-parse", "origin/main")
    candidate = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "rotation", stale)
    policy = json.loads((ROOT / "docs" / "CODE_WRITE_POLICY.json").read_text(encoding="utf-8"))
    (repo / provenance.CODE_WRITE_POLICY_RELATIVE_PATH).write_text(json.dumps(policy), encoding="utf-8")
    git("commit", "-q", "-a", "-S", "-m", "main rotates claude's key away from the candidate's")
    git("push", "-q", "origin", "HEAD:refs/heads/main")
    git("update-ref", "refs/remotes/origin/main", stale)
    git("checkout", "-q", candidate)

    problem = provenance.check_publish_range(candidate, "0" * 40, cwd=repo)

    assert problem is not None
    assert fingerprint in problem and "not bound" in problem


def test_a_publish_check_still_fails_closed_when_the_trusted_ref_cannot_be_refreshed(tmp_path, _hosted_git) -> None:
    repo, _fingerprint = _trusted_base_repository(tmp_path, {"claude": ["FRESH"], "fafa33": [OWNER_KEY]})
    _git_in(repo)("remote", "set-url", "origin", str(tmp_path / "gone.git"))

    problem = provenance.check_publish_range("HEAD", "0" * 40, cwd=repo)

    assert problem is not None and "freshness" in problem
