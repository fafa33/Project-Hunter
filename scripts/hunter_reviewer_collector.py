"""Trusted default-branch collector for ordered GitHub reviewer invocation evidence.

Never executes candidate code. A collector on a candidate ref cannot attest to
its own trust. GitHub's immutable artifact digest binds the receipt to the
verified default-branch workflow run and attempt.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import signal
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

import hunter_github_transport as transport
import hunter_governance_review_v2 as governance
import hunter_pre_ready_review as review
import hunter_review_orchestrator as orchestration

BASE_GENERATION = orchestration.BASE_GENERATION_ID

WORKFLOW = ".github/workflows/hunter-reviewer-collector.yml"
SCHEMA = "hunter.reviewer-collection.v1"
LIMIT = 2_000_000
EXTERNAL_PROMPT_LIMIT = 350_000
#: Structured result schema a workflow-dispatched reviewer publishes as its
#: run artifact. Nothing else in that artifact is admissible evidence.
LOCAL_REVIEW_SCHEMA = "hunter.local-review.v1"
#: The run name a dispatched reviewer workflow renders from its correlation
#: input. GitHub does not report workflow_dispatch inputs on a run, so the run
#: name is how this collector recognises the run its own dispatch produced.
LOCAL_REVIEW_RUN_NAME_PREFIX = "Hunter Local Reviewer "
#: A dispatched run has acknowledged the invocation only once a runner has
#: actually picked it up: a queued run proves nothing about runner availability,
#: which is exactly what the acknowledgement budget exists to decide.
STARTED_RUN_STATES = frozenset({"in_progress", "completed"})
#: Trigger schemes this collector can actually perform. A reviewer may not be
#: enabled in the pool with a trigger method outside this set -- see
#: ``unsupported_pool_triggers`` -- because an unperformable trigger aborts the
#: whole ordered collection before any later reviewer is attempted.
TRIGGER_SCHEMES = frozenset({"api", "github-pr-comment", "github-review-request", "github-workflow"})
#: Issue #560 PR #561 live proof. GitHub's automatic Copilot review is a *push*
#: behaviour configured by a ``copilot_code_review`` ruleset, not a consequence of
#: requesting a reviewer. On PR #561 ``requested_reviewers`` was accepted for both
#: review-request reviewers and produced no provider review at all, because ruleset
#: 23493180 carries ``review_on_push: false``.
COPILOT_CODE_REVIEW_RULE = "copilot_code_review"
#: The ref an automatic push review must cover: the pull request's base branch.
AUTOMATIC_PUSH_REVIEW_REF = "main"
#: A request that GitHub accepts proves the request was recorded, never that any
#: provider received, started or will ever answer it.
AUTOMATIC_PUSH_REVIEW_REASONS = frozenset(
    {
        "REVIEW_ON_PUSH",
        "NO_ACTIVE_COPILOT_CODE_REVIEW",
        "REVIEW_ON_PUSH_DISABLED",
        "RULESETS_UNREADABLE",
        "RULESETS_MALFORMED",
    }
)


def depends_on_automatic_push_review(agent: Mapping[str, Any]) -> bool:
    """Whether this review-request reviewer can only ever answer via a push-time automatic review."""

    if trigger_scheme(agent) != "github-review-request":
        return False
    return "copilot" in str(method_target(agent)).lower()


def _covered_refs(patterns: list[Any], ref: str) -> set[str]:
    """Ref names a ruleset pattern list covers.

    GitHub accepts a base branch as ``main``, ``refs/heads/main`` or ``~DEFAULT_BRANCH``, so
    ``main`` is treated as covered by any of those for this repository rather than by one
    spelling only, which would report a healthy ruleset as inapplicable.
    """

    if "~DEFAULT_BRANCH" in patterns:
        patterns = [*patterns, ref]
    return {pattern for pattern in patterns if isinstance(pattern, str)} | {
        pattern[len("refs/heads/") :]
        for pattern in patterns
        if isinstance(pattern, str) and pattern.startswith("refs/heads/")
    }


def ruleset_applies_to_ref(ruleset: Mapping[str, Any], ref: str) -> bool:
    """Whether this ruleset actually covers ``ref``.

    Applicability is never assumed. A repository ruleset may carry
    ``conditions.ref_name`` include/exclude lists, so a rule that never names the pull
    request's base branch is not applicable to it. Absent conditions mean the ruleset
    covers the whole repository, which is the one case where inclusion is not something
    that has to be proven.
    """

    conditions = ruleset.get("conditions")
    if conditions is None:
        return True
    if not isinstance(conditions, Mapping):
        return False
    ref_name = conditions.get("ref_name")
    if ref_name is None:
        return True
    if not isinstance(ref_name, Mapping):
        return False
    include, exclude = ref_name.get("include"), ref_name.get("exclude")
    if include is None and exclude is None:
        return True
    if not isinstance(include, list) or not isinstance(exclude, list):
        return False
    if ref in _covered_refs(exclude, ref):
        return False
    # An exclude-only conditions block proves nothing about inclusion, so it does not apply.
    return bool(include) and ref in _covered_refs(include, ref)


def automatic_push_review(repository: str, token: str, *, ref: str = AUTOMATIC_PUSH_REVIEW_REF) -> tuple[bool, str]:
    """Read-only: will GitHub actually run the automatic Copilot review on the next push?

    ``GET /repos/{owner}/{repo}/rulesets`` is a *summary* list: GitHub does not include each
    ruleset's ``rules`` there, so a rule read from the list is not merely incomplete, it is absent.
    This therefore uses the list only to identify candidate applicable active ruleset ids and reads
    every candidate's own detail endpoint, which is where ``copilot_code_review.parameters`` really
    lives. Reporting healthy rules as malformed would disable a reviewer that works.

    ``review_on_push: true`` on exactly one applicable active candidate is required. Missing,
    disabled, unreadable and malformed configurations all report ``False`` with their own reason,
    because every one of them means the same thing operationally: no automatic review will arrive.
    Nothing is ever mutated here; a repository owner changes its rulesets, not this collector.
    """

    try:
        rulesets = _pages(repository, token, "rulesets")
    except Exception:
        return False, "RULESETS_UNREADABLE"
    candidates: list[int] = []
    for ruleset in rulesets:
        if not isinstance(ruleset, Mapping):
            return False, "RULESETS_MALFORMED"
        if ruleset.get("enforcement") != "active" or ruleset.get("target") not in ("branch", "pull_request"):
            continue
        if not ruleset_applies_to_ref(ruleset, ref):
            continue
        identifier = ruleset.get("id")
        if type(identifier) is not int or identifier < 1:
            return False, "RULESETS_MALFORMED"
        candidates.append(identifier)
    if not candidates:
        return False, "NO_ACTIVE_COPILOT_CODE_REVIEW"
    applicable: list[Any] = []
    for identifier in candidates:
        try:
            detail = governance.request_json(repository, token, "GET", f"rulesets/{identifier}")
        except Exception:
            return False, "RULESETS_UNREADABLE"
        if not isinstance(detail, Mapping):
            return False, "RULESETS_MALFORMED"
        rules = detail.get("rules")
        if not isinstance(rules, list):
            return False, "RULESETS_MALFORMED"
        for rule in rules:
            if not isinstance(rule, Mapping):
                return False, "RULESETS_MALFORMED"
            if rule.get("type") == COPILOT_CODE_REVIEW_RULE:
                applicable.append(rule)
    if not applicable:
        return False, "NO_ACTIVE_COPILOT_CODE_REVIEW"
    if len(applicable) != 1:
        return False, "RULESETS_MALFORMED"
    parameters = applicable[0].get("parameters")
    if not isinstance(parameters, Mapping):
        return False, "RULESETS_MALFORMED"
    if parameters.get("review_on_push") is not True:
        return False, "REVIEW_ON_PUSH_DISABLED"
    return True, "REVIEW_ON_PUSH"


#: A workflow trigger names a workflow file, never a path: the value is
#: interpolated into an Actions API route, so a separator or traversal segment
#: would address a different resource entirely.
WORKFLOW_FILE_PATTERN = re.compile(r"[A-Za-z0-9._-]+\.ya?ml")
#: The defect terms a clear verdict has to deny. Denying the word "no" denies
#: nothing: "no way to tell whether the gate holds" says nothing at all about
#: defects, so a clear summary has to name what it found none of.
DEFECT_TERMS = ("findings", "defects", "issues", "blockers")
#: The closed qualifier vocabulary a denial may walk before its defect term.
#: The production Gemini review of PR #541 -- "No security, correctness, or
#: fail-closed defects identified." -- qualifies exactly these words, and the
#: external reviewer's own prompt asks for exactly these terms. An open word run
#: admitted a denial whose *subject* had changed, which is how contradictory
#: summaries read as clean: "no review was performed and possible issues remain"
#: walked "review was performed and possible" into the noun, and "no substantive
#: non-blocking issues were found" walked a negation a leading-word lookahead
#: could not see. Every word the run walks has to be a word that still denies
#: defects, or the denial is about something else and clears nothing.
CLEAR_DENIAL_QUALIFIERS = frozenset(
    {
        "additional",
        "blocking",
        "correctness",
        "exact-head",
        "fail-closed",
        "governance",
        "known",
        "major",
        "minor",
        "new",
        "outstanding",
        "remaining",
        "reproducible",
        "security",
        "substantive",
        "unresolved",
    }
)
#: Every word a denial run may consist of: the qualifiers, the conjunctions that
#: chain them, and the other defect terms the run denies before the one it lands
#: on ("no remaining substantive findings or issues"). Nothing else is
#: admissible between "no" and the defect term.
CLEAR_DENIAL_WORDS = CLEAR_DENIAL_QUALIFIERS | frozenset(DEFECT_TERMS) | {"and", "or"}
#: A denial is "no", the words it walks, and the defect term it lands on. The
#: run is captured so every word in it can be checked against
#: ``CLEAR_DENIAL_WORDS`` rather than trusted to be a qualifier.
CLEAR_DENIAL = re.compile(
    r"\bno\s+(?P<qualifier>(?:[\w-]+(?:\s*(?:,|and|or)\s*|\s+))*[ \t]*)" r"(?:" + "|".join(DEFECT_TERMS) + r")\b"
)
#: Codex's own marker that a body is an actual review rather than a provider
#: notice. The connector's quota denial links a usage dashboard and upgrade
#: instructions, so it is far longer than any minimum-substantive threshold and
#: cannot be told apart from a review by length. It carries no reviewed-commit
#: marker, so requiring one separates the two structurally instead.
CODEX_REVIEWED_COMMIT_MARKER = re.compile(r"\*\*reviewed commit:\*\*\s*`[0-9a-f]{7,40}`", re.IGNORECASE)
#: Wording that reports the review itself did not happen or could not. A
#: reviewer that performed no review has cleared nothing, so this is
#: unavailability even when the sentence also says "no".
REVIEW_NOT_PERFORMED = re.compile(
    r"\bno\s+(?:substantive|adversarial|hostile|independent|meaningful|thorough|complete|full|formal|proper"
    r"|conclusive|independent\s+hostile)?\s*reviews?\b"
    r"|\breviews?\s+(?:was|were|is|are|has|have)?\s*not\s+(?:performed|conducted|completed|carried\s+out|done)\b"
    r"|\b(?:did|do|does|could|couldn'?t|would|can|can'?t|unable\s+to|failed\s+to|never)\s+(?:\w+\s+){0,2}?reviews?\b"
    r"|\bnot\s+reviewed\b"
    r"|\breviews?\s+(?:skipped|unavailable|impossible|not\s+possible)\b"
    r"|\bwithout\s+(?:a|an|any)?\s*reviews?\b"
)
#: Language that concedes the possibility of a defect instead of denying one.
#: A review that leaves possible issues open has not cleared the candidate, and
#: the hedge can sit outside the denial clause entirely ("no review was
#: performed and possible issues remain"), so it is judged over the summary.
CLEAR_HEDGE = re.compile(
    r"\b(?:possible|possibly|potential|potentially|presumed|presumably|probable|probably"
    r"|may|might|could|can|cannot|apparently|seemingly|arguably|perhaps|likely|unlikely"
    r"|appears?|seems?|appeared|sounded|unclear|uncertain|uncertainty|unsure|doubt|doubts"
    r"|unknown|unverified|unconfirmed|undetermined|indeterminate|suspect(?:ed|s)?"
    r"|no\s+way\s+to|unable\s+to|not\s+able\s+to|couldn'?t\s+tell|can'?t\s+tell|insufficient)\b"
)
#: A denial that keeps, withholds, or disclaims a defect is not a denial of
#: defects: "no non-blocking issues" and "no issues other than" both report
#: defects while appearing to deny them.
NEGATED_DEFECT = re.compile(
    r"\bno\s+(?:not|non|never)\b"
    r"|\b(?:not|non)[\s-]?(?:blocking|blockers?|critical|catastrophic|severe|fatal|serious|substantive"
    r"|defects?|issues?|findings?|problems?|bugs?)\b"
    r"|\b(?:nothing\s+but|other\s+than|except\s+for|aside\s+from|besides|excluding)\b"
)
#: A summary that discloses severity alongside its denial is not admissible as a
#: clear result, whatever else it says. Unchanged from the guard that opened
#: this path, and never relaxed by the denial rules below.
DANGEROUS_SUMMARY = re.compile(
    r"\b(?:critical|unsafe|vulnerabilit|exploit\w*|blocking (?:finding|defect|issue)|must fix)\b"
)
#: A denial clears only what it denies. Whatever the summary says outside its
#: denials must not assert a defect or turn against the denial: "no blocking
#: defects, but one issue remains" denies blockers and then discloses an issue,
#: and "no security defects identified, but the implementation has a
#: correctness issue" denies one class and reports another. Rather than
#: enumerate such sentences, every denial span is removed and the residue is
#: judged: any defect noun, failure word, or contrastive connective left over is
#: a contradiction. Hyphen-aware boundaries keep compound qualifiers such as
#: "fail-closed" from reading as an assertion of failure.
DEFECT_ASSERTION = re.compile(
    r"(?<![\w-])(?:findings?|defects?|issues?|blockers?|bugs?|problems?|flaws?|regressions?|concerns?"
    r"|vulnerab\w*|broken|incorrect|wrong|fail(?:s|ed|ing|ures?)?)(?![\w-])"
)
CONTRADICTING_CONNECTIVE = re.compile(
    r"(?<![\w-])(?:but|however|although|though|yet|nevertheless|nonetheless|still|whereas|while)(?![\w-])"
)


def clear_summary_denies_defects(summary: str) -> bool:
    """Whether a clear summary unambiguously denies actual defects.

    A clear verdict is review authority, so it has to be an unambiguous denial
    of real findings, defects, issues, or blockers. Three things disqualify it.
    A summary that reports no review, or hedges, contradicts a clear result
    rather than supporting it. A denial whose walked words are not all defect
    words is denying something else -- the subject moved ("no review was
    performed and possible issues remain") or a negation was smuggled in past
    the noun ("no substantive non-blocking issues were found"). And a summary
    that discloses severity is unusable however it is phrased. Finally, nothing
    outside the denials may assert a defect or contrast with them, so a denial
    of one class cannot sit beside a disclosure of another. Every denial it
    makes has to qualify, so one incoherent denial is enough to fail the whole
    summary closed rather than be read past.
    """

    lower = summary.lower()
    if DANGEROUS_SUMMARY.search(lower):
        return False
    if REVIEW_NOT_PERFORMED.search(lower) or CLEAR_HEDGE.search(lower) or NEGATED_DEFECT.search(lower):
        return False
    denials = list(CLEAR_DENIAL.finditer(lower))
    if not denials or not all(
        set(re.findall(r"[\w-]+", denial.group("qualifier"))) <= CLEAR_DENIAL_WORDS for denial in denials
    ):
        return False
    residue = CLEAR_DENIAL.sub(" ", lower)
    return not (DEFECT_ASSERTION.search(residue) or CONTRADICTING_CONNECTIVE.search(residue))


def external_verdict(payload: dict[str, Any]) -> str:
    """Map provider JSON to authority states; malformed evidence fails over."""
    verdict_value = payload.get("verdict")
    summary_value = payload.get("summary")
    findings = payload.get("findings")
    if not isinstance(verdict_value, str) or not isinstance(summary_value, str) or not isinstance(findings, list):
        return "unavailable"
    verdict = verdict_value.strip().lower()
    summary = summary_value.strip()
    if not summary or verdict not in {"clear", "blocking"}:
        return "unavailable"
    actionable = all(
        isinstance(finding, dict)
        and isinstance(finding.get("severity"), str)
        and bool(finding["severity"].strip())
        and isinstance(finding.get("path"), str)
        and bool(finding["path"].strip())
        and (finding.get("line") is None or (type(finding.get("line")) is int and finding["line"] > 0))
        and isinstance(finding.get("evidence"), str)
        and bool(finding["evidence"].strip())
        for finding in findings
    )
    if findings and not actionable:
        return "unavailable"
    if verdict == "blocking" and not findings:
        return "unavailable"
    if verdict == "clear" and findings:
        return "blocking"
    if verdict == "clear":
        if not clear_summary_denies_defects(summary):
            return "unavailable"
    return verdict


#: A provider error body is read only far enough to recognise a small error
#: envelope, and only its ``error`` fields are ever retained. The collector
#: publishes this summary in a public review comment, so it must never carry a
#: body, a request header, or anything credential-shaped the provider echoed.
PROVIDER_ERROR_BODY_LIMIT = 4096
PROVIDER_ERROR_DETAIL_LIMIT = 160
PROVIDER_ERROR_SECRETS = re.compile(
    r"(?i)\bbearer\s+\S+"
    r"|\b(?:x-)?(?:api[-_]?key|authorization|access[-_]?token|token|secret)\b\s*[:=]\s*\S+"
    r"|\b(?:gsk|xai|sk|ghp|github_pat)[-_][A-Za-z0-9_-]{6,}"
    r"|\bAIza[A-Za-z0-9_-]{10,}"
    r"|\b[A-Za-z0-9_-]{40,}\b"
)
#: Closed, ordered causes, most specific first. A status alone cannot separate an
#: unusable key from a model this account may not call, a spent quota, and a
#: request the provider refuses.
PROVIDER_ERROR_CAUSES = (
    (
        "model_access",
        r"model[_ ]?not[_ ]?found|model[_ ]?access"
        r"|\bmodel\b\W+(?:\S+\W+){0,4}?(?:is\s+|are\s+)?(?:not\s+(?:found|available|supported|accessible|permitted"
        r"|allowed|enabled)|does\s+not\s+exist|unavailable|decommissioned|deprecated)"
        r"|(?:access|permission)\s+to\s+(?:the\s+|this\s+)?model\b",
    ),
    ("quota_or_account", "quota|rate_?limit|billing|credit|insufficient|usage|suspend|deactivat|account"),
    ("authentication_or_permission", "auth|api[-_ ]?key|credential|unauthori|forbidden|permission|access|denied"),
    ("malformed_request", "invalid|malformed|unsupported|validation|parameter|payload|too_?long|filter"),
)


def provider_http_error_summary(provider: str, exc: urllib.error.HTTPError, secret: str) -> str:
    """Name the cause of a provider HTTP failure without echoing anything secret.

    "groq HTTP 403" is indistinguishable between an unusable key, a model the
    account may not use, an exhausted quota and a request Groq will not accept,
    and the collector records permanent unavailability from it, so the cause has
    to survive. Only a bounded slice of the error envelope is parsed, only its
    known scalar fields are kept, and every fragment is redacted. Headers and the
    reason phrase are never read: the API key and bearer token live there.
    """

    def detail(value: Any) -> str:
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            return ""
        text = " ".join(str(value).split()).replace(secret, "[redacted]")
        text = PROVIDER_ERROR_SECRETS.sub("[redacted]", text)
        return "".join(character for character in text if character.isprintable())[:PROVIDER_ERROR_DETAIL_LIMIT]

    try:
        envelope = json.loads(exc.read(PROVIDER_ERROR_BODY_LIMIT) or b"")
    except Exception:
        envelope = None
    if not isinstance(envelope, dict):
        return f"{provider} HTTP {exc.code}"
    error = envelope.get("error")
    fields = error if isinstance(error, dict) else envelope
    # Evidence is weighed from most to least specific, and the first tier that
    # names a cause decides it: the provider's own error ``code``, then the
    # message, and only then the generic ``status``/``type`` class. A generic
    # ``forbidden`` or ``invalid_request_error`` therefore never masks a
    # specific ``model_not_found`` or "model is not available for this account".
    code, status, kind = (detail(fields.get(name)) for name in ("code", "status", "type"))
    message = detail(fields.get("message"))
    parts = [code, status, kind]
    cause = next(
        (
            name
            for tier in ((code,), (message,), (status, kind))
            for name, pattern in PROVIDER_ERROR_CAUSES
            if any(re.search(pattern, evidence, re.I) for evidence in tier)
        ),
        "unspecified",
    )
    # A numeric provider code only repeats the status this summary already carries.
    kept = " ".join(part for part in (*parts, message) if part and not part.isdigit())
    return f"{provider} HTTP {exc.code} [{cause}]{f': {kept}' if kept else ''}"


def configuration_digest(pool: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(pool, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def trigger_scheme(agent: Mapping[str, Any]) -> str:
    """The ``scheme`` half of a reviewer's ``scheme:target`` trigger method."""

    scheme, separator, _ = str(agent.get("trigger_method") or "").partition(":")
    return scheme if separator else ""


def method_target(agent: Mapping[str, Any]) -> str:
    """The ``target`` half of a reviewer's ``scheme:target`` trigger method."""

    return str(agent.get("trigger_method") or "").split(":", 1)[1].strip() if trigger_scheme(agent) else ""


def workflow_trigger_file(agent: Mapping[str, Any]) -> str:
    """The workflow file a ``github-workflow:`` reviewer dispatches."""

    if trigger_scheme(agent) != "github-workflow":
        raise ValueError("reviewer has no supported workflow trigger")
    workflow = str(agent["trigger_method"]).split(":", 1)[1].strip()
    if WORKFLOW_FILE_PATTERN.fullmatch(workflow) is None:
        raise ValueError("reviewer workflow trigger must name a bare workflow file")
    return workflow


def unsupported_pool_triggers(pool: Mapping[str, Any]) -> tuple[str, ...]:
    """Enabled reviewers whose declared trigger this collector cannot perform.

    Collection is ordered and fail-closed, so a reviewer enabled with a trigger
    nothing implements does not merely skip itself: its invocation raises, and
    every lower-priority reviewer behind it is never attempted. The pool guard
    therefore refuses the configuration rather than discovering it at run time.
    """

    return tuple(
        str(agent["id"])
        for agent in review.enabled_pool_reviewers(pool)
        if trigger_scheme(agent) not in TRIGGER_SCHEMES
    )


def local_review_state(result: Any, head: str, claims_id: str) -> str:
    """Map a published ``hunter.local-review.v1`` artifact to a reviewer state.

    Anything that is not an exact-head, claims-bound, internally consistent
    review is unavailability rather than a verdict: a reviewer that produced no
    usable evidence has not reviewed this candidate, and treating its silence as
    a result would either clear a candidate nothing reviewed or block one on a
    defect nobody found.
    """

    if not isinstance(result, dict) or result.get("schema") != LOCAL_REVIEW_SCHEMA:
        return "unavailable"
    if result.get("head_sha") != head or result.get("claims_id") != claims_id:
        return "unavailable"
    findings = result.get("findings")
    summary = result.get("summary")
    if not isinstance(findings, list) or not isinstance(summary, str) or not summary.strip():
        return "unavailable"
    verdict = result.get("verdict")
    if verdict == "findings":
        # A blocking verdict carrying no finding is self-contradictory; there is
        # no defect to act on, so it is unusable evidence rather than a blocker.
        return "blocking" if findings else "unavailable"
    if verdict == "clear":
        # A clear verdict that still lists findings fails closed to the findings.
        return "blocking" if findings else "clear"
    return "unavailable"


class Backend(Protocol):
    def head(self) -> str: ...
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
    def trigger(self, agent: dict[str, Any], number: int) -> dict[str, Any]: ...
    def responded(self, agent: dict[str, Any], trigger: dict[str, Any]) -> bool: ...
    def response_state(self, agent: dict[str, Any], trigger: dict[str, Any]) -> str: ...
    def acknowledged(self, agent: dict[str, Any], trigger: dict[str, Any]) -> bool: ...


def collect_attempts(
    pool: dict[str, Any],
    head: str,
    backend: Backend,
    *,
    progress: Callable[[list[dict[str, Any]], dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """Invoke every enabled reviewer in priority order and record what happened.

    Each invocation is budgeted twice, exactly as the pool declares it. The
    acknowledgement budget answers only "did this reviewer actually receive and
    start this exact-head job?", so a provider whose runner is absent yields to
    the next reviewer in seconds instead of parking the candidate for the whole
    review budget. The review deadline covers triggering, blocking reads and
    retry waits, and never restarts on acknowledgement. Both budgets are
    recorded on every attempt, because
    the trusted receipt verifier re-derives them from the pool.

    A reviewer the pool marks triage-only (``authority_eligible`` false) has its
    result recorded but cannot end the search: it is never review authority, so
    stopping on its verdict would leave the candidate with no authority at all.
    """

    records: list[dict[str, Any]] = []
    agents = sorted(review.enabled_pool_reviewers(pool), key=lambda a: a["priority"])
    for agent in agents:
        count = 1 + (pool["timeout_policy"]["retries_per_agent"] if agent["retryable"] else 0)
        for number in range(1, count + 1):
            start = backend.now()
            ack_deadline = start + agent["ack_timeout_seconds"]
            review_deadline = start + agent["review_timeout_seconds"]
            trigger: dict[str, Any] | None = None
            acknowledged = False
            ack_elapsed: float | None = None
            state = "waiting"

            def checkpoint(
                stage: str,
                trigger: dict[str, Any] | None,
                agent_id: str = agent["id"],
                attempt_number: int = number,
                started: float = start,
            ) -> None:
                if progress is not None:
                    progress(
                        records,
                        {
                            "agent_id": agent_id,
                            "attempt_number": attempt_number,
                            "stage": stage,
                            "trigger_id": trigger.get("id") if trigger else None,
                            "elapsed_seconds": backend.now() - started,
                        },
                    )

            checkpoint("before-trigger", trigger)
            try:
                with transport.request_deadline(review_deadline, clock=backend.now):
                    if backend.head() != head:
                        raise ValueError("HEAD changed before reviewer invocation")
                    transport.bounded_timeout(30)
                    trigger = backend.trigger(agent, number)
                    checkpoint("triggered", trigger)
                    transport.bounded_timeout(30)
                    # Native assignment is not a provider-start acknowledgement.
                    native_review_request = trigger_scheme(agent) == "github-review-request"
                    while True:
                        transport.bounded_timeout(30)
                        if backend.head() != head:
                            raise ValueError("HEAD changed during reviewer invocation")
                        transport.bounded_timeout(30)
                        checkpoint("response", trigger)
                        state = backend.response_state(agent, trigger)
                        transport.bounded_timeout(30)
                        if state in {"clear", "blocking", "unavailable", "completed_without_authority"}:
                            break
                        if state != "waiting":
                            raise ValueError(f"unsupported reviewer response state: {state}")
                        if not native_review_request and not acknowledged and backend.acknowledged(agent, trigger):
                            acknowledged = True
                            ack_elapsed = backend.now() - start
                        transport.bounded_timeout(30)
                        now = backend.now()
                        if not native_review_request and not acknowledged and now >= ack_deadline:
                            state = "unacknowledged"
                            break
                        if now >= review_deadline:
                            state = "timed_out"
                            break
                        if native_review_request:
                            # Fast initial observation, then at most one snapshot
                            # per minute during the bounded recovery opportunity.
                            elapsed = now - start
                            interval = 15 if elapsed < 30 else 30 if elapsed < 60 else 60
                            backend.sleep(min(interval, review_deadline - now))
                        elif acknowledged:
                            backend.sleep(min(15, review_deadline - now))
                        else:
                            backend.sleep(min(5, ack_deadline - now))
            except transport.RequestDeadlineExceeded:
                checkpoint("deadline-exceeded", trigger)
                if trigger is None:
                    # An interrupted POST may have reached the provider. Do not
                    # forge an attempt ID or an exhaustion receipt for it.
                    raise ValueError("reviewer trigger interrupted; invocation is ambiguous") from None
                state = "timed_out"
            except BaseException:
                checkpoint("interrupted", trigger)
                raise
            assert trigger is not None
            incomplete_blockers = state in {"timed_out", "unacknowledged"} and bool(trigger.get("incomplete_findings"))
            if incomplete_blockers:
                state = "blocking"
            if ack_elapsed is None:
                ack_elapsed = backend.now() - start
            records.append(
                {
                    "agent_id": agent["id"],
                    "priority": agent["priority"],
                    "ack_timeout_seconds": agent["ack_timeout_seconds"],
                    "review_timeout_seconds": agent["review_timeout_seconds"],
                    "trigger_method": agent["trigger_method"],
                    "evidence_parser": agent["evidence_parser"],
                    "retryable": agent["retryable"],
                    "attempt_number": number,
                    "trigger_id": trigger["id"],
                    "trigger_created_at": trigger["created_at"],
                    "collector_run_id": int(trigger.get("collector_run_id") or getattr(backend, "run_id", 0)),
                    "collector_run_attempt": int(
                        trigger.get("collector_run_attempt") or getattr(backend, "run_attempt", 0)
                    ),
                    # The legacy elapsed field also records observation time when
                    # there is no separate provider-start signal.
                    "ack_elapsed_seconds": ack_elapsed,
                    "provider_start_ack_observed": acknowledged,
                    **({"github_assignment": trigger["github_assignment"]} if "github_assignment" in trigger else {}),
                    "elapsed_seconds": backend.now() - start,
                    "outcome": state,
                    "reason_code": (
                        "INCOMPLETE_REVIEW_WITH_FINDINGS"
                        if incomplete_blockers
                        else (
                            "INVALID_REVIEW_RESULT"
                            if state == "unavailable" and trigger.get("invalid_result") is True
                            else (
                                trigger["request_error"]
                                if state == "unavailable" and "request_error" in trigger
                                else (
                                    "QUOTA_OR_USAGE_LIMIT"
                                    if state == "unavailable" and agent.get("id") == "codex"
                                    else {
                                        "unacknowledged": "NO_ACK_TIMEOUT",
                                        "timed_out": "REVIEW_TIMEOUT",
                                        "unavailable": (
                                            "PROVIDER_CONFIG_BLOCKED"
                                            if trigger.get("config_blocked") is True
                                            else "PROVIDER_UNAVAILABLE"
                                        ),
                                        "completed_without_authority": "PROVIDER_COMPLETED_WITHOUT_AUTHORITY",
                                        "blocking": "BLOCKING_FINDINGS",
                                        "clear": "CLEAR",
                                    }[state]
                                )
                            )
                        )
                    ),
                    "config_reason": trigger.get("config_reason"),
                    **(
                        {"finding_comment_ids": trigger["finding_comment_ids"]}
                        if trigger.get("finding_comment_ids")
                        else {}
                    ),
                    **({"review_completed": False} if incomplete_blockers else {}),
                    **({k: trigger[k] for k in ("provider", "response_digest", "head_sha") if k in trigger}),
                }
            )
            checkpoint("attempt-complete", trigger)
            if state in {"clear", "blocking"}:
                if agent.get("authority_eligible") is not False:
                    return records
                break
            if state in {"unavailable", "unacknowledged", "completed_without_authority"}:
                break
    return records


def valid_run(run: dict[str, Any], run_id: int, branch: str, revision: str) -> bool:
    return (
        run.get("id") == run_id
        and type(run.get("run_attempt")) is int
        and run["run_attempt"] >= 1
        and run.get("head_branch") == branch
        and governance._is_commit_sha(str(run.get("head_sha") or ""))
        and run.get("head_sha") == revision
        and run.get("path") == WORKFLOW
        and run.get("event") in {"workflow_dispatch", "pull_request_target"}
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
    )


def _run_on_default_branch_history(repository: str, token: str, branch: str, revision: str) -> bool:
    tip = governance.request_json(repository, token, "GET", f"commits/{branch}")
    if not isinstance(tip, dict) or not governance._is_commit_sha(str(tip.get("sha") or "")):
        raise ValueError("trusted default-branch tip is unavailable")
    payload = governance.request_json(repository, token, "GET", f"compare/{revision}...{tip['sha']}")
    if not isinstance(payload, dict):
        raise ValueError("default-branch ancestry comparison payload is malformed")
    return str(payload.get("status") or "") in {"ahead", "identical"}


def _pages(repository: str, token: str, path: str, key: str | None = None) -> list[dict[str, Any]]:
    results = []
    page = 1
    while True:
        payload = governance.request_json(repository, token, "GET", f"{path}?per_page=100&page={page}")
        batch = payload.get(key) if key and isinstance(payload, dict) else payload
        if not isinstance(batch, list) or not all(isinstance(item, dict) for item in batch):
            raise ValueError("malformed GitHub collection evidence")
        results.extend(batch)
        if len(batch) < 100:
            return results
        page += 1


def invocation_key(head: str, claims_id: str, agent_id: str, number: int, generation_id: str = BASE_GENERATION) -> str:
    """The identity that makes one reviewer invocation reusable, not repeatable.

    It deliberately excludes the collector run, so re-running the collector for
    an unchanged cycle adopts the invocation it already made instead of asking
    the reviewer twice. A remediation generation is the one thing that must make
    it a *different* invocation: once the blocking findings of the previous
    generation were resolved, the same reviewer has to be asked again about the
    same head. The base generation reproduces the original material exactly, so
    trigger comments and exhaustion receipts minted before remediation
    generations existed stay verifiable byte-for-byte.
    """

    material = f"{head}:{claims_id}:{agent_id}:{number}"
    if generation_id != BASE_GENERATION:
        material = f"{material}:{generation_id}"
    return hashlib.sha256(material.encode()).hexdigest()


def workflow_correlation_id(
    head: str, claims_id: str, agent_id: str, run_id: int, run_attempt: int, number: int
) -> str:
    """The identity a dispatched reviewer run renders as its run name.

    It binds the collector run and attempt as well as the candidate head, claims
    digest, reviewer and attempt number, so no two dispatches -- across retries,
    collector re-runs, concurrent candidates, or a manual dispatch -- can share
    one. Without that, an unrelated run of the same workflow on the same branch
    would be indistinguishable from this attempt's own acknowledgement and
    result.
    """

    material = f"{SCHEMA}:{head}:{claims_id}:{agent_id}:{run_id}:{run_attempt}:{number}"
    return hashlib.sha256(material.encode()).hexdigest()


def api_trigger_payload(
    head: str,
    claims_id: str,
    agent: dict[str, Any],
    run_id: int,
    run_attempt: int,
    number: int,
    generation_id: str = BASE_GENERATION,
) -> dict[str, Any]:
    if not str(agent["trigger_method"]).startswith("api:"):
        raise ValueError("reviewer has no supported API trigger")
    payload = {
        "schema": "hunter.reviewer-trigger.v1",
        "head_sha": head,
        "claims_id": claims_id,
        "reviewer_agent": str(agent["id"]),
        "collector_run_id": run_id,
        "collector_run_attempt": run_attempt,
        "attempt_number": number,
        "invocation_key": invocation_key(head, claims_id, str(agent["id"]), number, generation_id),
    }
    # The base generation is the absence of the field, never a field carrying a
    # base value, so a pre-remediation trigger comment stays byte-identical and
    # no two encodings of the same generation can exist.
    if generation_id != BASE_GENERATION:
        payload["remediation_generation_id"] = generation_id
    return payload


def api_trigger_body(
    head: str,
    claims_id: str,
    agent: dict[str, Any],
    run_id: int,
    run_attempt: int,
    number: int,
    generation_id: str = BASE_GENERATION,
) -> str:
    payload = api_trigger_payload(head, claims_id, agent, run_id, run_attempt, number, generation_id)
    return (
        json.dumps(payload, sort_keys=True)
        + f'\nInvocation key: {payload["invocation_key"]}.'
        + f'\nCollector invocation: {run_id}/{run_attempt}/{agent["id"]}/{number}.'
    )


def parse_api_trigger(body: str) -> dict[str, Any] | None:
    raw = body.strip()
    match = re.fullmatch(
        r"(?s)(\{.*\})\nInvocation key: ([0-9a-f]{64})\.\nCollector invocation: (\d+)/(\d+)/([a-z0-9_-]+)/(\d+)\.",
        raw,
    )
    if match is None:
        return None
    try:
        value = json.loads(match.group(1))
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    allowed = {
        "schema",
        "head_sha",
        "claims_id",
        "reviewer_agent",
        "collector_run_id",
        "collector_run_attempt",
        "attempt_number",
        "invocation_key",
    }
    if set(value) - {"remediation_generation_id"} != allowed:
        return None
    generation_id = value.get("remediation_generation_id", BASE_GENERATION)
    # A base generation must be encoded by omission, so the same generation can
    # never be spelled two ways and adopt two distinct invocation identities.
    if not isinstance(generation_id, str) or not orchestration.GENERATION_ID_PATTERN.fullmatch(generation_id):
        if "remediation_generation_id" in value:
            return None
        generation_id = BASE_GENERATION
    if value.get("schema") != "hunter.reviewer-trigger.v1":
        return None
    if not re.fullmatch(r"[0-9a-f]{40}", str(value.get("head_sha") or "")):
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", str(value.get("claims_id") or "")):
        return None
    reviewer_agent = str(value.get("reviewer_agent") or "")
    if reviewer_agent != match.group(5):
        return None
    if any(
        type(value.get(field)) is not int or int(value[field]) <= 0
        for field in ("collector_run_id", "collector_run_attempt")
    ):
        return None
    if type(value.get("attempt_number")) is not int or value["attempt_number"] <= 0:
        return None
    if (
        value["collector_run_id"] != int(match.group(3))
        or value["collector_run_attempt"] != int(match.group(4))
        or value["attempt_number"] != int(match.group(6))
        or value.get("invocation_key") != match.group(2)
    ):
        return None
    if value["invocation_key"] != invocation_key(
        value["head_sha"], value["claims_id"], reviewer_agent, value["attempt_number"], generation_id
    ):
        return None
    return value


def api_result_body(
    head: str,
    claims_id: str,
    agent: dict[str, Any],
    run_id: int,
    trigger_id: int,
    verdict: str,
    summary: str,
    findings: list[dict[str, Any]],
    digest: str,
) -> str:
    return json.dumps(
        {
            "schema": "hunter.reviewer-result.v1",
            "head_sha": head,
            "claims_id": claims_id,
            "reviewer_agent": str(agent["id"]),
            "collector_run_id": run_id,
            "trigger_id": trigger_id,
            "verdict": verdict,
            "summary": summary,
            "findings": findings,
            "response_digest": digest,
        },
        sort_keys=True,
    )


def parse_api_result(body: str) -> dict[str, Any] | None:
    raw = body.strip()
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    allowed = {
        "schema",
        "head_sha",
        "claims_id",
        "reviewer_agent",
        "collector_run_id",
        "trigger_id",
        "verdict",
        "summary",
        "findings",
        "response_digest",
    }
    if set(value) != allowed:
        return None
    if value.get("schema") != "hunter.reviewer-result.v1":
        return None
    if not re.fullmatch(r"[0-9a-f]{40}", str(value.get("head_sha") or "")):
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", str(value.get("claims_id") or "")):
        return None
    if str(value.get("reviewer_agent") or "") not in {"gemini", "groq"}:
        return None
    if type(value.get("collector_run_id")) is not int or value["collector_run_id"] <= 0:
        return None
    if type(value.get("trigger_id")) is not int or value["trigger_id"] <= 0:
        return None
    if value.get("verdict") not in {"clear", "blocking", "unavailable"}:
        return None
    if not isinstance(value.get("summary"), str) or not isinstance(value.get("findings"), list):
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", str(value.get("response_digest") or "")):
        return None
    return value


REVIEW_COMPLETION_INSTRUCTION = (
    "Complete all independently reviewable changed surfaces before the final verdict. "
    "Continue after each independent finding, aggregate every actionable finding, and do not claim "
    "completion if the review is partial or its required evidence is unavailable. "
)


def trigger_body(
    head: str,
    claims_id: str,
    agent: dict[str, Any],
    run_id: int,
    run_attempt: int,
    number: int,
    generation_id: str = BASE_GENERATION,
) -> str:
    method = str(agent["trigger_method"])
    if not (
        method.startswith("github-pr-comment:") or method.startswith("github-review-request:")
    ) or not governance.reviewer_login(agent):
        raise ValueError("reviewer has no supported authenticated GitHub trigger")
    ack = {
        "schema": "hunter.review-ack.v1",
        "head_sha": head,
        "claims_id": claims_id,
        "verdict": "clear",
        "summary": "<your substantive review summary>",
        "collector_run_id": run_id,
    }
    # As in the API payload, the base generation is the absence of the line.
    generation_line = "" if generation_id == BASE_GENERATION else f"\nRemediation generation: {generation_id}."
    return (
        (method.split(":", 1)[1] if method.startswith("github-pr-comment:") else "Trusted GitHub review request")
        + f"\nReview exact HEAD {head} and the complete review request in "
        f"{review.REVIEW_RELATIVE_PATH}. Report any blocking findings; do not issue a clear verdict if any remain. "
        + REVIEW_COMPLETION_INSTRUCTION
        + "After completing the substantive review, if all requested claims are satisfied and no blockers remain, "
        "reply with only this JSON result, filling in your own substantive summary: "
        + json.dumps(ack)
        + f'\nCollector invocation: {run_id}/{run_attempt}/{agent["id"]}/{number}.'
        + generation_line
        + f'\nInvocation key: {invocation_key(head, claims_id, str(agent["id"]), number, generation_id)}.'
    )


def parse_native_trigger(body: str) -> dict[str, Any] | None:
    """Parse Hunter's canonical authenticated GitHub reviewer trigger."""
    match = re.search(
        r"Review exact HEAD ([0-9a-f]{40}).*?\"claims_id\": \"([0-9a-f]{64})\".*?"
        r"Collector invocation: (\d+)/(\d+)/([a-z0-9_-]+)/(\d+)\.\n"
        r"(?:Remediation generation: ([0-9a-f]{16})\.\n)?"
        r"Invocation key: ([0-9a-f]{64})\.",
        body,
        re.S,
    )
    if match is None:
        return None
    head, claims_id, run_id, run_attempt, agent_id, attempt, generation, key = match.groups()
    number = int(attempt)
    generation_id = generation or BASE_GENERATION
    if key != invocation_key(head, claims_id, agent_id, number, generation_id):
        return None
    return {
        "head_sha": head,
        "claims_id": claims_id,
        "reviewer_agent": agent_id,
        "collector_run_id": int(run_id),
        "collector_run_attempt": int(run_attempt),
        "attempt_number": number,
        "remediation_generation_id": generation_id,
    }


class GitHubBackend:
    def __init__(
        self,
        repository: str,
        token: str,
        pr: int,
        head: str,
        claims_id: str,
        run_id: int,
        run_attempt: int,
        generation_id: str = BASE_GENERATION,
    ):
        self.repository, self.token, self.pr = repository, token, pr
        self.expected_head, self.claims_id = head, claims_id
        self.run_id, self.run_attempt = run_id, run_attempt
        self.generation_id = generation_id
        self._default_branch: str | None = None

    def default_branch(self) -> str:
        """The trusted default branch, which is the only ref a reviewer may run from."""

        if self._default_branch is None:
            repo = governance.request_json(self.repository, self.token, "GET", "")
            branch = str(repo.get("default_branch") or "") if isinstance(repo, dict) else ""
            if not branch:
                raise ValueError("trusted default branch is unavailable")
            self._default_branch = branch
        return self._default_branch

    def head(self) -> str:
        pr = governance.request_json(self.repository, self.token, "GET", f"pulls/{self.pr}")
        if not isinstance(pr, dict) or pr.get("state") != "open":
            raise ValueError("pull request is unavailable or closed")
        return str(pr["head"]["sha"])

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def _candidate_diff(self) -> str | None:
        pr = governance.request_json(self.repository, self.token, "GET", f"pulls/{self.pr}")
        if not isinstance(pr, dict) or not isinstance(pr.get("base"), dict):
            raise ValueError("pull request base ref is unavailable")
        if str((pr.get("head") or {}).get("sha") or "") != self.expected_head:
            raise ValueError("HEAD changed before immutable diff acquisition")
        base_sha = str(pr["base"].get("sha") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", base_sha):
            raise ValueError("pull request base SHA is invalid")
        url = f"https://api.github.com/repos/{self.repository}/compare/{base_sha}...{self.expected_head}"
        req = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github.v3.diff"}
        )
        with urllib.request.urlopen(req, timeout=transport.bounded_timeout(30)) as response:
            data = response.read(EXTERNAL_PROMPT_LIMIT + 1)
        if len(data) > EXTERNAL_PROMPT_LIMIT:
            return None
        return data.decode("utf-8", errors="strict")

    def _invoke_external(self, agent: dict[str, Any], number: int) -> dict[str, Any]:
        provider = str(agent["trigger_method"]).split(":", 1)[1]
        secret_name = {"gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY"}.get(provider)
        key = os.environ.get(secret_name or "", "")
        if not key:
            return {"verdict": "unavailable", "summary": f"{provider} API key unavailable"}
        candidate_diff = self._candidate_diff()
        if candidate_diff is None:
            return {
                "verdict": "unavailable",
                "summary": f"{provider} unavailable: exact-head diff exceeds bounded external reviewer context budget",
            }
        prompt = (
            "You are an independent hostile code reviewer. Review the COMPLETE exact-head diff below. "
            f"Repository={self.repository} PR={self.pr} HEAD={self.expected_head} claims_id={self.claims_id}. "
            "Return JSON only with verdict, summary, and findings. findings must be an array of objects with severity, path, line, and evidence. "
            "Use clear only when no substantive correctness, security, governance, exact-head, or fail-closed defect remains; clear requires an empty findings array. "
            "Blocking requires at least one structured actionable finding. Never return blocking without findings. "
            + REVIEW_COMPLETION_INSTRUCTION
            + "\n\nDIFF:\n"
            + candidate_diff
        )
        if provider == "gemini":
            url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.7-flash:generateContent"
            headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
            body: dict[str, Any] = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json"},
            }
        elif provider == "groq":
            url = "https://api.groq.com/openai/v1/chat/completions"
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
            body = {
                "model": "openai/gpt-oss-120b",
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0,
            }
        else:
            raise ValueError(f"unsupported external reviewer: {provider}")
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            # The provider call is the review execution itself, so it is bounded
            # by the reviewer's review budget, not by its acknowledgement budget.
            with urllib.request.urlopen(
                req, timeout=transport.bounded_timeout(int(agent["review_timeout_seconds"]))
            ) as response:
                raw = response.read(LIMIT + 1)
        except urllib.error.HTTPError as exc:
            if exc.code in {400, 401, 403, 408, 413, 429, 500, 502, 503, 504}:
                return {"verdict": "unavailable", "summary": provider_http_error_summary(provider, exc, key)}
            raise
        except (TimeoutError, urllib.error.URLError):
            return {"verdict": "unavailable", "summary": f"{provider} transport unavailable"}
        if len(raw) > LIMIT:
            raise ValueError("external reviewer response too large")
        envelope = json.loads(raw)
        if provider == "gemini":
            text = envelope["candidates"][0]["content"]["parts"][0]["text"]
        else:
            text = envelope["choices"][0]["message"]["content"]
        result = json.loads(text) if isinstance(text, str) else text
        if not isinstance(result, dict):
            raise ValueError("external reviewer returned malformed JSON")
        return result

    def _post_comment(self, body: str) -> dict[str, Any]:
        result = governance.request_json(
            self.repository, self.token, "POST", f"issues/{self.pr}/comments", {"body": body}
        )
        if not isinstance(result, dict) or type(result.get("id")) is not int or not result.get("created_at"):
            raise ValueError("GitHub did not confirm trusted collector evidence")
        return result

    def _api_result(self, agent: dict[str, Any], trigger: dict[str, Any]) -> dict[str, Any] | None:
        trigger_record = parse_api_trigger(str(trigger.get("body") or ""))
        if trigger_record is None:
            raise ValueError("external reviewer trigger evidence is malformed")
        if (
            trigger_record["head_sha"] != self.expected_head
            or trigger_record["claims_id"] != self.claims_id
            or trigger_record["reviewer_agent"] != str(agent["id"])
        ):
            raise ValueError("external reviewer response is not exact-head bound")
        matches = []
        for item in _pages(self.repository, self.token, f"issues/{self.pr}/comments"):
            if (item.get("user") or {}).get("login", "").lower() != "github-actions[bot]":
                continue
            result = parse_api_result(str(item.get("body") or ""))
            if result is None:
                continue
            if (
                result["head_sha"] == trigger_record["head_sha"]
                and result["claims_id"] == trigger_record["claims_id"]
                and result["reviewer_agent"] == trigger_record["reviewer_agent"]
                and result["collector_run_id"] == trigger_record["collector_run_id"]
                and result["trigger_id"] == int(trigger.get("id") or 0)
            ):
                matches.append({**result, "comment_id": int(item.get("id") or 0)})
        if not matches:
            return None
        return min(matches, key=lambda item: int(item.get("comment_id") or 0))

    def _workflow_run(self, trigger: dict[str, Any]) -> dict[str, Any] | None:
        """The trusted default-branch run this exact dispatch produced, or nothing.

        Selection is by the dispatch's own correlation identity, which the
        reviewer workflow renders as its run name. Event, branch, workflow path
        and timestamp are shared by every dispatch of this workflow, so without
        the correlation a concurrent candidate's run, an earlier attempt's run,
        or a manual dispatch could be read as this attempt's acknowledgement and
        result.
        """

        correlation = str(trigger.get("correlation_id") or "")
        workflow = str(trigger.get("workflow") or "")
        if not correlation or not workflow:
            return None
        branch = self.default_branch()
        payload = governance.request_json(
            self.repository,
            self.token,
            "GET",
            f"actions/workflows/{workflow}/runs?event=workflow_dispatch&branch={branch}&per_page=100",
        )
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
        expected_name = LOCAL_REVIEW_RUN_NAME_PREFIX + correlation
        matches = [
            run
            for run in (runs if isinstance(runs, list) else [])
            if isinstance(run, dict)
            and str(run.get("event") or "") == "workflow_dispatch"
            and str(run.get("head_branch") or "") == branch
            and str(run.get("path") or "") == f".github/workflows/{workflow}"
            and expected_name in {str(run.get("name") or ""), str(run.get("display_title") or "")}
        ]
        return min(matches, key=lambda run: int(run.get("id") or 0), default=None)

    def _adopt_workflow_run(self, trigger: dict[str, Any]) -> dict[str, Any] | None:
        """Bind the trigger record to the run its dispatch produced."""

        run = self._workflow_run(trigger)
        if run is None:
            return None
        trigger["id"] = int(run.get("id") or 0)
        trigger["created_at"] = str(run.get("created_at") or trigger.get("created_at") or "")
        return run

    def _dispatch_workflow_reviewer(self, agent: dict[str, Any], number: int) -> dict[str, Any]:
        """Dispatch a reviewer workflow from the trusted default branch.

        The dispatch ref is the default branch, never the candidate head, so the
        reviewer that runs is the trusted one; the candidate is passed to it as
        data. A dispatch the trusted branch cannot accept -- the workflow is not
        on it yet, or this token may not drive it -- is reviewer unavailability,
        not a candidate defect, so the ordered pool continues to the next
        reviewer instead of aborting the whole collection.
        """

        workflow = workflow_trigger_file(agent)
        correlation = workflow_correlation_id(
            self.expected_head, self.claims_id, str(agent["id"]), self.run_id, self.run_attempt, number
        )
        pending = {
            "id": 0,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "kind": "github-workflow",
            "workflow": workflow,
            "correlation_id": correlation,
            "collector_run_id": self.run_id,
            "collector_run_attempt": self.run_attempt,
        }
        if self._adopt_workflow_run(pending) is not None:
            return pending
        try:
            governance.request_json(
                self.repository,
                self.token,
                "POST",
                f"actions/workflows/{workflow}/dispatches",
                {
                    "ref": self.default_branch(),
                    "inputs": {
                        "pr_number": governance.transport.workflow_pr_input(self.pr),
                        "head_sha": self.expected_head,
                        "claims_id": self.claims_id,
                        "correlation_id": correlation,
                    },
                },
            )
        except governance.transport.GitHubRequestError as exc:
            if exc.status_code in {403, 404, 422}:
                return {**pending, "state": "unavailable", "dispatch_status": exc.status_code}
            raise
        return pending

    def _workflow_review_state(self, trigger: dict[str, Any]) -> str:
        """The reviewer state a dispatched run has actually established."""

        if str(trigger.get("state") or "") == "unavailable":
            return "unavailable"
        run = self._adopt_workflow_run(trigger)
        if run is None or str(run.get("status") or "") != "completed":
            return "waiting"
        if str(run.get("conclusion") or "") != "success":
            return "unavailable"
        result = local_review_result(self.repository, self.token, int(run["id"]), self.pr, self.expected_head)
        return local_review_state(result, self.expected_head, self.claims_id)

    def invocation_marker(self, agent: dict[str, Any], number: int) -> str:
        """The comment marker that identifies this collector's own invocation.

        It is the single seam through which an already-posted reviewer trigger is
        recognised and adopted, which is why it has to carry the remediation
        generation: without it a superseded generation's trigger would be adopted
        forever and the remediated head could never be reviewed again.
        """

        key = invocation_key(self.expected_head, self.claims_id, str(agent["id"]), number, self.generation_id)
        return f"Invocation key: {key}."

    def _existing_trigger(self, agent: dict[str, Any], number: int) -> dict[str, Any] | None:
        marker = self.invocation_marker(agent, number)
        matches = [
            item
            for item in _pages(self.repository, self.token, f"issues/{self.pr}/comments")
            if (item.get("user") or {}).get("login", "").lower() == "github-actions[bot]"
            and marker in str(item.get("body") or "")
        ]
        return min(matches, key=lambda x: int(x.get("id") or 0), default=None)

    def _blocked_trigger(self, agent: dict[str, Any], number: int, reason: str) -> dict[str, Any]:
        """The recorded attempt for a reviewer whose automatic review cannot happen, with its reason."""

        trigger = self._existing_trigger(agent, number) or self._post_comment(
            trigger_body(
                self.expected_head, self.claims_id, agent, self.run_id, self.run_attempt, number, self.generation_id
            )
        )
        trigger["collector_run_id"] = self.run_id
        trigger["state"] = "unavailable"
        trigger["config_blocked"] = True
        trigger["reason_code"] = "PROVIDER_CONFIG_BLOCKED"
        trigger["config_reason"] = reason
        return trigger

    def trigger(self, agent: dict[str, Any], number: int) -> dict[str, Any]:
        method = str(agent["trigger_method"])
        scheme = trigger_scheme(agent)
        if scheme not in TRIGGER_SCHEMES:
            raise ValueError("reviewer has no supported authenticated GitHub trigger")
        if scheme == "github-workflow":
            return self._dispatch_workflow_reviewer(agent, number)
        if depends_on_automatic_push_review(agent):
            # Issue #560 PR #561: before relying on an automatic push-time review, prove the
            # configuration that produces one. A request GitHub accepts is not provider
            # execution, so without a verified ``review_on_push`` there is nothing to wait for:
            # fail over in this pass instead of parking the candidate for a whole review budget
            # and then reporting a timeout as if a reviewer had declined. The gate precedes the
            # existing-trigger adoption so an owner who fixes the ruleset is picked up on the next
            # cycle, and it is read-only: the owner changes the ruleset, never this collector.
            enabled, reason = automatic_push_review(self.repository, self.token)
            if not enabled:
                blocked = self._blocked_trigger(agent, number, reason)
                return blocked
        existing = self._existing_trigger(agent, number)
        if existing is not None:
            m = re.search(r"Collector invocation: (\d+)/(\d+)/", str(existing.get("body") or ""))
            existing["collector_run_id"] = int(m.group(1)) if m else self.run_id
            existing["collector_run_attempt"] = int(m.group(2)) if m else self.run_attempt
            if method.startswith("api:"):
                result = self._api_result(agent, existing)
                if result is None:
                    raise ValueError("persisted API invocation has no verifiable result")
                existing.update(
                    provider=method.split(":", 1)[1],
                    response_digest=result.get("response_digest"),
                    head_sha=self.expected_head,
                    state=result.get("verdict"),
                    result_comment_id=result.get("comment_id"),
                )
            return existing
        if method.startswith("github-review-request:"):
            trigger = self._post_comment(
                trigger_body(
                    self.expected_head, self.claims_id, agent, self.run_id, self.run_attempt, number, self.generation_id
                )
            )
            reviewer = method_target(agent)
            assignment = "unconfirmed"
            http_status = None
            try:
                response = governance.request_json(
                    self.repository,
                    self.token,
                    "POST",
                    f"pulls/{self.pr}/requested_reviewers",
                    {"reviewers": [reviewer]},
                )
                reviewers = response.get("requested_reviewers") if isinstance(response, dict) else None
                if isinstance(reviewers, list) and any(
                    isinstance(item, dict) and str(item.get("login") or "").lower() == reviewer.lower()
                    for item in reviewers
                ):
                    assignment = "confirmed"
            except transport.RequestDeadlineExceeded:
                # The POST may have landed; preserve the existing ambiguous-invocation path.
                raise
            except Exception as exc:
                failure = exc.last if isinstance(exc, transport.GitHubUnavailable) else exc
                if isinstance(failure, transport.GitHubRequestError):
                    http_status = failure.status_code
                trigger["state"] = "unavailable"
                trigger["request_error"] = (
                    "GITHUB_ASSIGNMENT_QUOTA_LIMIT"
                    if isinstance(failure, transport.GitHubRequestError) and failure.quota_exhausted
                    else "GITHUB_ASSIGNMENT_UNCONFIRMED"
                )
            trigger["collector_run_id"] = self.run_id
            trigger["github_assignment"] = assignment
            # This bounded diagnostic is available before the final receipt. It
            # never claims Codex started and never prints payloads or error text.
            print(
                "[Hunter reviewer delivery] "
                + json.dumps(
                    {
                        "run_id": self.run_id,
                        "run_attempt": self.run_attempt,
                        "trigger_id": trigger["id"],
                        "head_sha": self.expected_head,
                        "github_assignment": assignment,
                        "http_status": http_status,
                        "request_error": trigger.get("request_error"),
                    },
                    sort_keys=True,
                ),
                flush=True,
            )
            return trigger
        if method.startswith("api:"):
            provider = method.split(":", 1)[1]
            trigger = self._post_comment(
                api_trigger_body(
                    self.expected_head,
                    self.claims_id,
                    agent,
                    self.run_id,
                    self.run_attempt,
                    number,
                    self.generation_id,
                )
            )
            payload = self._invoke_external(agent, number)
            state = "unavailable" if payload.get("verdict") == "unavailable" else external_verdict(payload)
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            result_comment = self._post_comment(
                api_result_body(
                    self.expected_head,
                    self.claims_id,
                    agent,
                    self.run_id,
                    int(trigger["id"]),
                    state,
                    str(payload.get("summary") or ""),
                    payload.get("findings") if isinstance(payload.get("findings"), list) else [],
                    digest,
                )
            )
            if state == "clear":
                self._post_comment(
                    json.dumps(
                        {
                            "schema": "hunter.review-ack.v1",
                            "head_sha": self.expected_head,
                            "claims_id": self.claims_id,
                            "verdict": "clear",
                            "summary": str(
                                payload.get("summary") or "Independent API review found no blocking defects."
                            ),
                            "collector_run_id": self.run_id,
                            "trigger_id": int(trigger["id"]),
                            "reviewer_agent": str(agent["id"]),
                            "response_digest": digest,
                        },
                        sort_keys=True,
                    )
                )
            return {
                **trigger,
                "provider": provider,
                "response_digest": digest,
                "head_sha": self.expected_head,
                "state": state,
                "invalid_result": state == "unavailable" and payload.get("verdict") != "unavailable",
                "result_comment_id": result_comment["id"],
                "collector_run_id": self.run_id,
            }
        body = trigger_body(
            self.expected_head, self.claims_id, agent, self.run_id, self.run_attempt, number, self.generation_id
        )
        result = self._post_comment(body)
        result["collector_run_id"] = self.run_id
        return result

    @staticmethod
    def _native_clear(body: str, head: str) -> bool:
        return governance.native_codex_clear_review(body, head)

    @staticmethod
    def _unavailable(body: str) -> bool:
        text = body.lower()
        normalized = " ".join(text.split())
        # A body carrying Codex's own reviewed-commit marker is a review, not a
        # provider notice. Denial wording is matched below by anchor because the
        # real quota denial is long prose, so without this a substantive review
        # that merely quotes or discusses the denial would be classified
        # unavailable and fail the chain over. The genuine denial carries no such
        # marker, so requiring one keeps it recognised.
        if CODEX_REVIEWED_COMMIT_MARKER.search(text):
            return False
        if (
            re.fullmatch(r"(?:codex )?usage limit reached\.?(?: try again later\.?)?", normalized)
            or re.fullmatch(r"codex is temporarily unavailable\. please try again later\.?", normalized)
            or re.fullmatch(r"to use codex(?: here)?, create a codex account and connect to github\.?", normalized)
        ):
            return True
        # Issue #534: the connector's real quota denial is prose, not a fixed
        # string, and it is the only authenticated negative signal Codex emits.
        # Matching it by anchor rather than by equality is deliberate: the body
        # links a usage dashboard and upgrade instructions that vary by account,
        # so an exact match silently failed to recognise a genuinely exhausted
        # provider and the attempt then consumed the whole 1800-second review
        # budget. The anchors are the denial itself, so a substantive review that
        # merely discusses limits is still read as a review, not as absence.
        if "you have reached your codex usage limits" in normalized:
            return True
        if "codex usage limits have been reached" in normalized:
            return True
        if re.search(r"codex (?:is )?(?:temporarily |currently )?unavailable[.!]", normalized):
            return True
        return False

    def _exact_head_native_clear(self, reviews: list[dict[str, Any]] | None = None) -> bool:
        """Whether authenticated Codex already cleared this exact HEAD.

        A clear is bound to the commit it names, not to when it was written. The
        trigger timestamp therefore cannot invalidate it: a review of this exact
        HEAD that predates a later trigger (for example a remediation
        generation's) still reviewed this immutable content. Only the clear
        outcome is adopted regardless of ordering, and only as an authenticated
        review object, the one form governance adopts. A review that carries
        findings keeps requiring a response after the trigger, because
        remediation owes a fresh review. Only the latest Codex review can be that
        clear. HEAD mutation invalidates the clear:
        the review's commit_id and its named reviewed commit then no longer
        match the exact HEAD.
        """

        # Governance's own latest-review selection and adoption predicate, so a
        # clear counts here only if it is the newest admissible Codex review and
        # governance would adopt it. A malformed collection raises, as it does in
        # governance, rather than being skipped.
        # Standalone callers have no snapshot. An observed empty page is authoritative.
        if reviews is None:
            reviews = _pages(self.repository, self.token, f"pulls/{self.pr}/reviews")
        # The current observation is shared by the clear and response checks.
        # The current collector invocation is the trusted provenance boundary;
        # bind only while evaluating its own response, never as a global/manual
        # dispatch-suppression shortcut.
        bound = governance.bind_native_codex_reviews_to_claims(reviews, self.expected_head, self.claims_id)
        return governance.latest_codex_review_is_exact_head_clear(bound, self.expected_head, self.claims_id)

    def response_state(self, agent: dict[str, Any], trigger: dict[str, Any]) -> str:
        if trigger.get("state") == "unavailable":
            return "unavailable"
        if trigger_scheme(agent) == "github-workflow":
            return self._workflow_review_state(trigger)
        if str(agent["trigger_method"]).startswith("api:"):
            result = self._api_result(agent, trigger)
            if result is None:
                return "waiting"
            return str(result["verdict"])
        login = governance.reviewer_login(agent)
        created = str(trigger["created_at"])
        reviews = _pages(self.repository, self.token, f"pulls/{self.pr}/reviews")
        if agent.get("id") == "codex" and self._exact_head_native_clear(reviews):
            if trigger.get("incomplete_findings"):
                trigger["incomplete_findings"] = False
                return "blocking"
            return "clear"
        matching_reviews = [
            item
            for item in reviews
            if (item.get("user") or {}).get("login", "").lower() == login
            and str(item.get("submitted_at") or "") >= created
            and item.get("commit_id") == self.expected_head
        ]
        if matching_reviews:
            item = max(matching_reviews, key=lambda value: int(value.get("id") or 0))
            state = str(item.get("state") or "").upper()
            body = str(item.get("body") or "")
            if state == "CHANGES_REQUESTED":
                return "blocking"
            if state == "APPROVED":
                if agent.get("id") == "codex" and trigger.get("incomplete_findings"):
                    trigger["incomplete_findings"] = False
                    return "blocking"
                return "clear"
            if state == "COMMENTED":
                if agent.get("id") == "codex" and governance._substantive_review_body(body):
                    return "clear" if self._native_clear(body, self.expected_head) else "blocking"
                if agent.get("id") == "copilot":
                    comments = _pages(self.repository, self.token, f"pulls/{self.pr}/reviews/{item['id']}/comments")
                    verdict = governance.native_copilot_verdict(body, len(comments))
                    return verdict if verdict != "unknown" else "blocking"
                if governance._substantive_review_body(body):
                    return "blocking"
        summary_completed = False
        completed_at = ""
        last_partial_at = ""
        unavailable = False
        clear_seen = False
        blocking_seen = False
        blocking_completed = False
        finding_ids: set[int] = set(trigger.get("finding_comment_ids", ()))
        for item in _pages(self.repository, self.token, f"issues/{self.pr}/comments"):
            if (item.get("user") or {}).get("login", "").lower() != login:
                continue
            body = str(item.get("body") or "")
            # A native Codex completion summary is genuine provider activity,
            # but NOT the claims-bound review/approval required for clear.
            # Stop waiting once the exact-head provider completed; report
            # completion without authority and keep review authority separate.
            # A later actionable review takes precedence (handled above).
            if agent.get("id") == "codex" and body.startswith("<!-- codex-pull-request-review-summary -->"):
                if governance.native_codex_summary_completed(body, self.expected_head):
                    summary_completed = True
                    completed_at = max(completed_at, str(item.get("created_at") or ""))
                # A running, malformed or foreign summary is not a verdict.
                continue
            if str(item.get("created_at") or "") < created:
                continue
            ack = governance.review_acknowledgement(body)
            if (
                ack is not None
                and ack["head_sha"] == self.expected_head
                and ack["claims_id"] == self.claims_id
                and ack.get("collector_run_id") == int(trigger.get("collector_run_id") or self.run_id)
                and ack.get("trigger_id") == int(trigger.get("id") or 0)
            ):
                clear_seen = True
                continue
            if agent.get("id") == "codex" and self._native_clear(body, self.expected_head):
                clear_seen = True
                continue
            if self._unavailable(body):
                unavailable = True
                continue
            if governance._substantive_review_body(body):
                blocking_seen = True
                if type(item.get("id")) is int and item["id"] > 0:
                    finding_ids.add(item["id"])
                marker = re.search(r"\*\*reviewed commit:\*\*\s*`([0-9a-f]{7,40})`", body, re.IGNORECASE)
                if agent.get("id") != "codex" or (marker and self.expected_head.startswith(marker.group(1).lower())):
                    blocking_completed = True
                else:
                    last_partial_at = max(last_partial_at, str(item.get("created_at") or ""))
        if finding_ids:
            trigger["finding_comment_ids"] = sorted(finding_ids)
        if blocking_seen or trigger.get("incomplete_findings"):
            if blocking_completed or (summary_completed and completed_at >= last_partial_at) or clear_seen:
                trigger["incomplete_findings"] = False
                return "blocking"
            trigger["incomplete_findings"] = True
            return "waiting"
        if clear_seen:
            return "clear"
        return "completed_without_authority" if summary_completed else "unavailable" if unavailable else "waiting"

    def responded(self, agent: dict[str, Any], trigger: dict[str, Any]) -> bool:
        return self.response_state(agent, trigger) in {"clear", "blocking"}

    def acknowledged(self, agent: dict[str, Any], trigger: dict[str, Any]) -> bool:
        """Whether this reviewer has demonstrably received and started the job.

        Acknowledgement is the strongest delivery signal each trigger scheme
        actually exposes, and it is deliberately not the same question as
        "has it answered?". A dispatched workflow is acknowledged only once a
        runner picked the run up, because a queued run is exactly the offline-Mac
        case the short budget exists to fail over from.

        Issue #560 PR #561: for ``github-review-request`` the acknowledged signal is an
        authenticated *review object* by that reviewer for this exact head, and nothing
        weaker. GitHub accepting ``requested_reviewers`` only records the request, and
        this collector's own trigger comment proves nothing about the provider at all --
        neither is provider execution, so neither may start the long review budget. A
        reviewer with no automatic review path therefore fails over on the short
        acknowledgement budget with the truth, instead of appearing to run for minutes.
        For the synchronous ``api:`` scheme the provider call itself returns, so delivery
        is settled the moment the trigger exists.
        """

        if trigger_scheme(agent) == "github-workflow":
            if str(trigger.get("state") or "") == "unavailable":
                return False
            run = self._adopt_workflow_run(trigger)
            return run is not None and str(run.get("status") or "") in STARTED_RUN_STATES
        if trigger_scheme(agent) == "github-review-request":
            if str(trigger.get("state") or "") == "unavailable":
                return False
            login = governance.reviewer_login(agent)
            created = str(trigger.get("created_at") or "")
            reviews = _pages(self.repository, self.token, f"pulls/{self.pr}/reviews")
            return any(
                (item.get("user") or {}).get("login", "").lower() == login
                and str(item.get("submitted_at") or "") >= created
                and item.get("commit_id") == self.expected_head
                for item in reviews
            )
        if agent.get("id") == "codex" and trigger_scheme(agent) == "github-pr-comment":
            # No proven public automatic re-review API exists for Codex, and an ``@codex``
            # comment is not one: a comment proves the collector wrote it, not that Codex
            # received or started anything. Only a real exact-head review acknowledges, so an
            # unprovable start fails over on the short budget rather than being faked.
            login = governance.reviewer_login(agent)
            created = str(trigger.get("created_at") or "")
            reviews = _pages(self.repository, self.token, f"pulls/{self.pr}/reviews")
            return any(
                (item.get("user") or {}).get("login", "").lower() == login
                and str(item.get("submitted_at") or "") >= created
                and item.get("commit_id") == self.expected_head
                for item in reviews
            )
        # A synchronous API call provides a real delivery acknowledgement.
        return type(trigger.get("id")) is int and int(trigger["id"]) > 0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def download_artifact(repository: str, token: str, artifact_id: int) -> bytes:
    url = f"https://api.github.com/repos/{repository}/actions/artifacts/{artifact_id}/zip"
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=transport.bounded_timeout(30)) as response:
            data = response.read(LIMIT + 1)
    except urllib.error.HTTPError as exc:
        location = exc.headers.get("Location", "")
        if exc.code != 302 or not location.startswith("https://"):
            raise
        # The signed download URL is issued by GitHub. Never forward the API bearer token.
        with urllib.request.urlopen(location, timeout=transport.bounded_timeout(30)) as response:
            data = response.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("review receipt archive is too large")
    return data


def local_review_result(repository: str, token: str, run_id: int, pr: int, head: str) -> dict[str, Any] | None:
    """The structured review a dispatched reviewer run published, or nothing.

    The artifact is addressed by the run that produced it and by the exact head
    it was dispatched for, and its immutable GitHub digest is re-derived from the
    bytes that were actually downloaded, so a result cannot be substituted from
    another run, another candidate, or a rewritten archive. Anything unreadable
    is no result at all; the caller reads that as unavailability rather than as
    a verdict.
    """

    name = f"hunter-local-review-{pr}-{head}"
    artifacts = [
        item
        for item in _pages(repository, token, f"actions/runs/{run_id}/artifacts", "artifacts")
        if item.get("name") == name
    ]
    if len(artifacts) != 1 or artifacts[0].get("expired") is not False:
        return None
    artifact = artifacts[0]
    if (artifact.get("workflow_run") or {}).get("id") != run_id:
        return None
    archive = download_artifact(repository, token, int(artifact["id"]))
    if artifact.get("digest") != "sha256:" + hashlib.sha256(archive).hexdigest():
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            if bundle.namelist() != ["reviewer-result.json"]:
                return None
            if bundle.getinfo("reviewer-result.json").file_size > LIMIT:
                return None
            payload = json.loads(bundle.read("reviewer-result.json"))
    except (zipfile.BadZipFile, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _verify_workflow_trigger(
    repository: str,
    token: str,
    agent: Mapping[str, Any],
    record: Mapping[str, Any],
    number: int,
    *,
    head: str,
    claims_id: str,
    branch: str,
    run_id: int,
    run_attempt: int,
    seen: set[tuple[str, int]],
) -> None:
    """Re-derive a recorded workflow-dispatched invocation from GitHub itself.

    The recorded identity is the reviewer run, so the run is fetched and every
    property that makes it *this* invocation is recomputed rather than trusted:
    the workflow the pool declares, the trusted default branch, the dispatch
    event, and the correlation identity this exact collector run, attempt,
    candidate head, claims digest and attempt number produce. A dispatch the
    trusted branch never accepted has no run at all, which is admissible only as
    recorded unavailability.
    """

    trigger_id = int(record["trigger_id"])
    if trigger_id == 0:
        # No run was ever observed for this dispatch: the trusted branch refused
        # it, or no runner picked it up inside the acknowledgement budget. Those
        # are the only two outcomes such an attempt may claim -- a verdict or a
        # spent review budget would assert a run that demonstrably never ran.
        if record.get("outcome") not in {"unavailable", "unacknowledged"}:
            raise ValueError("a workflow reviewer with no trusted run must record unavailability")
        return
    seen.add(("github-workflow", trigger_id))
    workflow = workflow_trigger_file(agent)
    expected_name = LOCAL_REVIEW_RUN_NAME_PREFIX + workflow_correlation_id(
        head,
        claims_id,
        str(agent["id"]),
        int(record.get("collector_run_id") or run_id),
        int(record.get("collector_run_attempt") or run_attempt),
        number,
    )
    try:
        payload = governance.request_json(repository, token, "GET", f"actions/runs/{trigger_id}")
    except Exception as exc:
        raise ValueError("trusted reviewer trigger evidence is unavailable") from exc
    if (
        not isinstance(payload, dict)
        or str(payload.get("path") or "") != f".github/workflows/{workflow}"
        or str(payload.get("event") or "") != "workflow_dispatch"
        or str(payload.get("head_branch") or "") != branch
        or expected_name not in {str(payload.get("name") or ""), str(payload.get("display_title") or "")}
        or str(payload.get("created_at") or "") != str(record.get("trigger_created_at") or "")
    ):
        raise ValueError("actual trusted reviewer trigger mismatch")


def load_exhaustion(
    repository: str, token: str, pr: int, head: str, pool: dict[str, Any], run_id: Any, authority_type: str
) -> dict[str, Any]:
    """Verify a trusted collector receipt for `authority_type` at this exact head.

    `authority_type` carries no default. The last-resort guard is the only
    authority that has to clear the extra live snapshot gates below, and it is
    recognised by comparing this argument against the pool's declared
    `last_resort`; a default here would let a caller that forgot to pass it be
    read as some other reviewer and skip those gates entirely.
    """
    if type(run_id) is not int or run_id <= 0:
        raise ValueError("a trusted collector run id is required")
    backend = GitHubBackend(repository, token, pr, head, "", run_id, 1)
    if backend.head() != head:
        raise ValueError("collector receipt does not match the current pull-request HEAD")
    repo = governance.request_json(repository, token, "GET", "")
    branch = repo["default_branch"]
    run = governance.request_json(repository, token, "GET", f"actions/runs/{run_id}")
    revision = str(run.get("head_sha") or "") if isinstance(run, dict) else ""
    if not isinstance(run, dict) or not valid_run(run, run_id, branch, revision):
        raise ValueError("collector did not execute the trusted default-branch revision")
    if not _run_on_default_branch_history(repository, token, branch, revision):
        raise ValueError("collector run is no longer on trusted default-branch history")
    name = f'hunter-reviewer-results-{head}-{run["run_attempt"]}'
    artifacts = [
        a for a in _pages(repository, token, f"actions/runs/{run_id}/artifacts", "artifacts") if a.get("name") == name
    ]
    if len(artifacts) != 1 or artifacts[0].get("expired") is not False:
        raise ValueError("unique immutable collector artifact is unavailable")
    artifact = artifacts[0]
    if (artifact.get("workflow_run") or {}).get("id") != run_id:
        raise ValueError("artifact belongs to another run")
    archive = download_artifact(repository, token, int(artifact["id"]))
    if artifact.get("digest") != "sha256:" + hashlib.sha256(archive).hexdigest():
        raise ValueError("collector artifact digest mismatch")
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        if bundle.namelist() != ["reviewer-results.json"] or bundle.getinfo("reviewer-results.json").file_size > LIMIT:
            raise ValueError("malformed collector archive")
        receipt = json.loads(bundle.read("reviewer-results.json"))
    expected = {
        "schema": SCHEMA,
        "repository": repository,
        "pr_number": pr,
        "head_sha": head,
        "run_id": run_id,
        "run_attempt": run["run_attempt"],
        "configuration_digest": configuration_digest(pool),
    }
    if not isinstance(receipt, dict) or any(receipt.get(k) != v for k, v in expected.items()):
        raise ValueError("collector identity/configuration mismatch")
    if (
        type(receipt.get("pr_number")) is not int
        or type(receipt.get("run_id")) is not int
        or type(receipt.get("run_attempt")) is not int
    ):
        raise ValueError("collector numeric identity fields must be integers")
    if not re.fullmatch("[0-9a-f]{64}", str(receipt.get("claims_id") or "")):
        raise ValueError("collector claims digest is malformed")
    receipt_generation = receipt.get("remediation_generation_id", BASE_GENERATION)
    if not isinstance(receipt_generation, str) or (
        receipt_generation != BASE_GENERATION and not orchestration.GENERATION_ID_PATTERN.fullmatch(receipt_generation)
    ):
        raise ValueError("collector remediation generation is malformed")
    # Exhaustion is generation-scoped evidence, not a permanent property of the
    # head: once the blocking findings of that generation were resolved, every
    # reviewer it recorded as exhausted is owed another invocation, so reusing
    # the receipt would authorise a lower-priority reviewer over one that has not
    # actually been asked about the remediated state.
    if receipt_generation != orchestration.current_remediation_generation(
        repository, token, pr, head, receipt["claims_id"]
    ):
        raise ValueError("collector receipt predates the current remediation generation")
    agents = review.enabled_pool_reviewers(pool)
    own = next((a["priority"] for a in agents if a["id"] == authority_type), float("inf"))
    # Ordering evidence covers every *enabled* reviewer above this authority, so
    # a reviewer the collector skipped is still caught positionally. Exhaustion
    # evidence is emitted only for the *authority-eligible* ones: a triage-only
    # reviewer is never review authority, so there is nothing for it to exhaust,
    # and naming it in reviewer_attempts would be rejected by the shared
    # authority verifier as an unknown agent.
    required = sorted((a for a in agents if a["priority"] < own), key=lambda a: a["priority"])
    records = receipt.get("attempts")
    if not isinstance(records, list):
        raise ValueError("collector attempts are missing")
    result = []
    offset = 0
    seen: set[tuple[str, int]] = set()
    for agent in required:
        authority_eligible = agent.get("authority_eligible") is not False
        scheme = trigger_scheme(agent)
        count = 1 + (pool["timeout_policy"]["retries_per_agent"] if agent["retryable"] else 0)
        # How many invocations this reviewer actually cost. Only a silent
        # timeout is retried, so a reviewer that answered or declared itself
        # unavailable settles on its first attempt; claiming the full retry
        # budget for it would assert invocations that never happened.
        spent = 0
        for number in range(1, count + 1):
            if offset >= len(records) or not isinstance(records[offset], dict):
                raise ValueError("enabled reviewer was skipped or not fully retried")
            record = records[offset]
            offset += 1
            spent = number
            expected_attempt = {
                k: agent[k]
                for k in (
                    "priority",
                    "ack_timeout_seconds",
                    "review_timeout_seconds",
                    "trigger_method",
                    "evidence_parser",
                    "retryable",
                )
            }
            expected_attempt.update(agent_id=agent["id"], attempt_number=number)
            elapsed = record.get("elapsed_seconds")
            outcome = record.get("outcome")
            # A triage-only reviewer may legitimately have answered; only an
            # authority-eligible reviewer has to have been exhausted.
            allowed_outcomes = (
                {"timed_out", "unavailable", "unacknowledged", "completed_without_authority"}
                if authority_eligible
                else {"timed_out", "unavailable", "unacknowledged", "completed_without_authority", "clear", "blocking"}
            )
            elapsed_valid = (
                type(elapsed) in (int, float)
                and 0 <= elapsed < 7200
                and (outcome != "timed_out" or elapsed >= agent["review_timeout_seconds"])
                and (outcome != "unacknowledged" or elapsed >= agent["ack_timeout_seconds"])
            )
            if (
                any(record.get(k) != v for k, v in expected_attempt.items())
                or outcome not in allowed_outcomes
                or type(record.get("priority")) is not int
                or type(record.get("ack_timeout_seconds")) is not int
                or type(record.get("review_timeout_seconds")) is not int
                or type(record.get("retryable")) is not bool
                or type(record.get("attempt_number")) is not int
                or not elapsed_valid
            ):
                raise ValueError("trusted timeout/configuration/retry result mismatch")
            trigger_id = record.get("trigger_id")
            if type(trigger_id) is not int or trigger_id < 0 or (scheme, trigger_id) in seen:
                raise ValueError("duplicate or invalid invocation identity")
            if scheme == "github-workflow":
                _verify_workflow_trigger(
                    repository,
                    token,
                    agent,
                    record,
                    number,
                    head=head,
                    claims_id=receipt["claims_id"],
                    branch=branch,
                    run_id=run_id,
                    run_attempt=run["run_attempt"],
                    seen=seen,
                )
                if outcome != "timed_out":
                    break
                continue
            if trigger_id == 0:
                raise ValueError("duplicate or invalid invocation identity")
            seen.add((scheme, trigger_id))
            try:
                trigger = governance.request_json(repository, token, "GET", f"issues/comments/{trigger_id}")
            except Exception as exc:
                raise ValueError("trusted reviewer trigger evidence is unavailable") from exc
            if str(agent["trigger_method"]).startswith("api:"):
                parsed_trigger = parse_api_trigger(str(trigger.get("body") or ""))
                expected_trigger = api_trigger_payload(
                    head,
                    receipt["claims_id"],
                    agent,
                    int(record.get("collector_run_id") or run_id),
                    int(record.get("collector_run_attempt") or run["run_attempt"]),
                    number,
                    receipt_generation,
                )
                body_matches = parsed_trigger == expected_trigger
            else:
                expected_body = trigger_body(
                    head,
                    receipt["claims_id"],
                    agent,
                    int(record.get("collector_run_id") or run_id),
                    int(record.get("collector_run_attempt") or run["run_attempt"]),
                    number,
                    receipt_generation,
                )
                # This is an already-authenticated immutable collector run
                # and artifact. The exact legacy instruction is historical
                # exhaustion evidence only; new invocations always request
                # full review. Identity, timestamps, bot and claims are
                # independently checked below exactly as before.
                body_matches = trigger.get("body") in {
                    expected_body,
                    expected_body.replace(REVIEW_COMPLETION_INSTRUCTION, "", 1),
                }
            if (
                not body_matches
                or trigger.get("created_at") != record.get("trigger_created_at")
                or (trigger.get("user") or {}).get("login") != "github-actions[bot]"
                or trigger.get("issue_url") != f"https://api.github.com/repos/{repository}/issues/{pr}"
            ):
                raise ValueError("actual trusted reviewer trigger mismatch")
            live_state = GitHubBackend(
                repository,
                token,
                pr,
                head,
                receipt["claims_id"],
                int(record.get("collector_run_id") or run_id),
                int(record.get("collector_run_attempt") or run["run_attempt"]),
                receipt_generation,
            ).response_state(agent, trigger)
            if live_state in {"clear", "blocking"}:
                raise ValueError("higher-priority reviewer is available; exhaustion cannot be reused")
            if outcome == "completed_without_authority" and (agent["id"] != "codex" or live_state != outcome):
                raise ValueError("recorded reviewer completion is no longer verifiable")
            if outcome == "unavailable" and live_state != "unavailable":
                raise ValueError("recorded reviewer unavailability is no longer verifiable")
            if outcome == "timed_out" and live_state == "unavailable":
                raise ValueError("collector timeout receipt disagrees with explicit reviewer unavailability")
            if str(agent["trigger_method"]).startswith("api:"):
                api_result = GitHubBackend(
                    repository,
                    token,
                    pr,
                    head,
                    receipt["claims_id"],
                    int(record.get("collector_run_id") or run_id),
                    int(record.get("collector_run_attempt") or run["run_attempt"]),
                    receipt_generation,
                )._api_result(agent, trigger)
                if api_result is None:
                    raise ValueError("trusted API reviewer result evidence is unavailable")
                if api_result["response_digest"] != record.get("response_digest"):
                    raise ValueError("trusted API reviewer result digest mismatch")
                if record.get("provider") != str(agent["trigger_method"]).split(":", 1)[1]:
                    raise ValueError("trusted API reviewer provider mismatch")
                if record.get("head_sha") != head:
                    raise ValueError("trusted API reviewer head binding mismatch")
            if outcome != "timed_out":
                break
        if not authority_eligible:
            continue
        terminal = records[offset - 1].get("outcome") if spent else "timed_out"
        result.append(
            {
                "agent_id": agent["id"],
                "status": "exhausted",
                "reason": (
                    "trusted reviewer reported explicit unavailability"
                    if terminal == "unavailable"
                    else (
                        "trusted reviewer completed without approval authority"
                        if terminal == "completed_without_authority"
                        else "trusted collector timed out every configured invocation"
                    )
                ),
                "ack_timeout_seconds": agent["ack_timeout_seconds"],
                "review_timeout_seconds": agent["review_timeout_seconds"],
                "failure_class": (
                    "permanent" if terminal in {"unavailable", "completed_without_authority"} else "transient"
                ),
                "attempt_count": spent,
                "invocation_reference": f"actions/runs/{run_id}",
            }
        )
    if backend.head() != head:
        raise ValueError("pull-request HEAD changed while collector evidence was verified")
    evidence: dict[str, Any] = {"reviewer_attempts": result, "collector_run_id": run_id}
    if authority_type == str(pool["last_resort"]):
        threads, thread_error = governance.read_unresolved_review_threads(repository, token, pr)
        if thread_error or threads:
            raise ValueError(thread_error or "last-resort review requires zero unresolved threads")
        trusted_state, trusted_detail = governance.read_verified_upgrade_status(repository, token, head, pr)
        if trusted_state != "success":
            raise ValueError(trusted_detail or "last-resort review requires successful trusted preflight")
        checks = _pages(repository, token, f"commits/{head}/check-runs", "check_runs")
        preflights = [item for item in checks if item.get("name") == "Governance Agent Preflight"]
        latest = max(preflights, key=lambda item: int(item.get("id") or 0), default=None)
        if not latest or latest.get("status") != "completed" or latest.get("conclusion") != "success":
            raise ValueError("last-resort review requires successful independent Governance Agent Preflight")
        evidence.update(
            {
                "fallback_reason": "trusted collector exhausted every configured higher-priority reviewer",
                "unresolved_thread_count": 0,
                "governance_state": "success",
                "trusted_preflight_state": "success",
                "structured_evidence_status": "complete",
            }
        )
    return evidence


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument(
        "--generation",
        default=BASE_GENERATION,
        help="Remediation generation this run was dispatched for; empty to use whatever the evidence derives.",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch("[0-9a-f]{40}", args.head):
        raise ValueError("exact HEAD is required")
    declared_generation = str(args.generation or BASE_GENERATION).strip()
    if declared_generation != BASE_GENERATION and not orchestration.GENERATION_ID_PATTERN.fullmatch(
        declared_generation
    ):
        raise ValueError("remediation generation identity is malformed")
    repository, token = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    run_id, run_attempt = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
    pool, error = review.load_reviewer_pool()
    if pool is None or error:
        raise ValueError(error)
    state, document, error = governance.read_head_pre_ready_review(repository, token, args.head)
    if state != "present" or not isinstance(document, dict):
        raise ValueError(f"review request unavailable: {error}")
    claims_id = review.review_id(document["claims"])
    if document.get("review_request") != {"schema": "hunter.review-request.v1", "claims_id": claims_id}:
        raise ValueError("an explicit current review request is required")
    # The dispatched generation correlates the run; it never authorises it. This
    # trusted default-branch collector derives the generation itself from the
    # authenticated review-thread state, so the generation a reviewer invocation
    # is spent against is always the evidence's and never the dispatcher's. An
    # input is therefore only ever checked *against* that derivation: a
    # generation the evidence does not support fails closed instead of being
    # used. The pull-request-target entry point supplies none at all -- it has no
    # run name to correlate -- and reviews the generation the evidence derives.
    generation = orchestration.current_remediation_generation(repository, token, args.pr, args.head, claims_id)
    if declared_generation and declared_generation != generation:
        raise ValueError("dispatched remediation generation is not the one trusted review-thread state derives")
    backend = GitHubBackend(repository, token, args.pr, args.head, claims_id, run_id, run_attempt, generation)
    progress_path = args.output.with_name("reviewer-progress.json")

    def checkpoint(attempts: list[dict[str, Any]], current: dict[str, Any]) -> None:
        # Diagnostic-only schema/name: never admissible as a completed receipt.
        diagnostic = {
            "schema": "hunter.reviewer-progress.v1",
            "complete": False,
            "repository": repository,
            "pr_number": args.pr,
            "head_sha": args.head,
            "run_id": run_id,
            "run_attempt": run_attempt,
            "claims_id": claims_id,
            "remediation_generation_id": generation,
            "configuration_digest": configuration_digest(pool),
            "attempts": attempts,
            "current": current,
        }
        temporary = progress_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(diagnostic, indent=2) + "\n")
        temporary.replace(progress_path)

    attempts = collect_attempts(pool, args.head, backend, progress=checkpoint)
    if backend.head() != args.head:
        raise ValueError("HEAD changed before receipt publication")
    receipt = {
        "schema": SCHEMA,
        "repository": repository,
        "pr_number": args.pr,
        "head_sha": args.head,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "claims_id": claims_id,
        "remediation_generation_id": generation,
        "configuration_digest": configuration_digest(pool),
        "attempts": attempts,
    }
    args.output.write_text(json.dumps(receipt, indent=2) + "\n")
    return 0


class CollectorInterrupted(BaseException):
    """Runner termination is incomplete evidence, never provider exhaustion."""


def main() -> int:
    pool, error = review.load_reviewer_pool()
    if pool is None or error:
        raise ValueError(error)
    previous = signal.getsignal(signal.SIGTERM)

    def terminate(_signum: int, _frame: Any) -> None:
        raise CollectorInterrupted("collector runner interrupted")

    signal.signal(signal.SIGTERM, terminate)
    try:
        # Includes admission reads and final publication checks; the workflow
        # reserves additional time for artifact upload and runner shutdown.
        with transport.request_deadline(time.monotonic() + review.reviewer_chain_worst_case_seconds(pool)):
            return _main()
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    raise SystemExit(main())
