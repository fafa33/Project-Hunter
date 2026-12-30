"""Control-domain lifecycle recorder (ADR 0037 D1, D2, D2a, D8; state machine spec sections 3, 5 and 6).

Every control job after ``authorize`` (``bind``, ``record-validation``, ``finalize``, the scheduled
reconcile and the candidate-PR record job) runs one :func:`step`:

1. verify the anchor ruleset with authenticated reads; any mismatch is the global freeze;
2. read and verify the Issue ledger, including the provenance of every record's writing run (AT-44);
3. observe definitive GitHub facts for the active authorization; an indefinite read is a no-op;
4. :func:`hunter.automation.issue_agent_state.advance` decides at most one step;
5. the decision becomes exactly one signed record, CAS-appended, or a nonce-bound resume dispatch.

Nothing here executes the model, candidate content or a publication credential. The configuration is
repository-pinned (read at ``control_sha``, never from the environment); while it is unprovisioned every
entry point fails closed with ``MISSING_CONFIGURATION`` before any read or write.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey

from hunter.auth.scoped_files import read_scoped_file
from hunter.automation import issue_agent_knowledge as knowledge
from hunter.automation import issue_agent_remediation as remediation
from hunter.automation import issue_agent_state as state
from hunter.automation.issue_agent_execution import MAX_PREFLIGHT_FAILED_TESTS
from hunter.automation.issue_agent_execution import PREFLIGHT_TEST_ID_RE as PREFLIGHT_TEST_ID_PATTERN
from hunter.automation.issue_agent_roles import RECEIPT_SCHEMA_VERSION, WriterIdentity
from hunter.automation.issue_agent_transport import (
    MAX_PLAINTEXT_BYTES,
    TransportBinding,
    TransportIntegrityError,
    header,
    recipient_key_id,
)
from hunter.evidence_intelligence.historical_evidence_adjudication import split_owner_disposition
from hunter.evidence_intelligence.knowledge_extraction_authority import (
    KnowledgeExtractionError,
    validate_owner_adjudication,
)

TRUST_ROOTS_PATH: Final = Path("config/issue_agent_trust_roots.json")
TRUST_ROOTS_SCHEMA_VERSION: Final = "hunter-issue-agent-trust-roots-v1"

LIFECYCLE_WORKFLOW: Final = ".github/workflows/hunter-issue-agent-trigger.yml"
RECONCILE_WORKFLOW: Final = ".github/workflows/hunter-issue-agent-reconcile.yml"
CANDIDATE_PR_WORKFLOW: Final = ".github/workflows/hunter-issue-agent-candidate-pr.yml"
KNOWLEDGE_WORKFLOW: Final = ".github/workflows/hunter-issue-agent-knowledge.yml"
SOURCE_HANDLING_BOOTSTRAP_WORKFLOW: Final = ".github/workflows/hunter-issue-agent-source-handling-bootstrap.yml"
PREFLIGHT_WORKFLOW_FILE: Final = "hunter-pre-pr-preflight.yml"


@dataclass(frozen=True, slots=True)
class WriterWorkflow:
    events: frozenset[str]
    #: ledger role -> the job ids of this workflow allowed to write as that role
    jobs: Mapping[str, frozenset[str]]


#: The only runs whose records are valid (ADR 0037 D2 check 5, AT-44). Anything else is ``STATE_CORRUPT``.
WRITERS: Final[Mapping[str, WriterWorkflow]] = {
    LIFECYCLE_WORKFLOW: WriterWorkflow(
        frozenset({"issues", "workflow_dispatch"}),
        {
            "authorize": frozenset({"authorize"}),
            # ADR 0041 F4: ``bind-fallback`` binds the admitted fallback's result in the same run.
            "bind": frozenset({"bind", "resume-bind", "bind-fallback"}),
            # ADR 0041 F1: the owner's explicit approve/reject label run.
            "owner-decision": frozenset({"fallback-decision"}),
            "record-validation": frozenset({"record-validation"}),
            "finalize": frozenset({"finalize"}),
        },
    ),
    RECONCILE_WORKFLOW: WriterWorkflow(
        frozenset({"schedule", "workflow_dispatch", "workflow_run"}),
        # ADR 0039 L7: the resolver's real trusted job id is `resolve-finding`. A record that names
        # any other job (for example the old literal `resolve`) can never be produced by a trusted
        # run and is refused by run_provenance(), fail-closed.
        {
            "reconcile": frozenset({"reconcile", "resolve-finding"}),
            "remediate": frozenset({"reconcile"}),
        },
    ),
    CANDIDATE_PR_WORKFLOW: WriterWorkflow(frozenset({"workflow_run"}), {"candidate-pr-record": frozenset({"record"})}),
    KNOWLEDGE_WORKFLOW: WriterWorkflow(
        frozenset({"workflow_run", "schedule", "workflow_dispatch"}),
        {"knowledge-ingest": frozenset({"knowledge-ingest"})},
    ),
    SOURCE_HANDLING_BOOTSTRAP_WORKFLOW: WriterWorkflow(
        frozenset({"workflow_dispatch"}),
        {"source-handling-bootstrap": frozenset({"source-handling-bootstrap"})},
    ),
}

#: The lifecycle job that owns each non-terminal stage (state machine spec section 4).
#: ADR 0039 L4: the bounded finding count one remediation authorization may carry.
MAX_REMEDIATION_FINDINGS: Final = 16
STAGE_JOBS: Final[Mapping[str, str]] = {
    state.AUTHORIZED: "execute",
    state.FALLBACK_AUTHORIZED: "execute-fallback",
    state.RESULT_BOUND: "validate",
    state.VALIDATED: "publish",
}
OUTCOME_SCHEMA_VERSION: Final = "hunter-issue-agent-stage-outcome-v1"
COMPLETION_DEADLINE: Final = timedelta(hours=24)
#: ADR 0041 F1: a fallback result gets the same publish window the primary gets at authorization, from its own bind.
FALLBACK_PUBLISH_DEADLINE: Final = timedelta(hours=6)
FALLBACK_DECISIONS: Final = frozenset({"approve", "reject"})
MAX_ARTIFACT_BYTES: Final = MAX_PLAINTEXT_BYTES * 2 + 64 * 1024
_ACTIVE_RUN_STATUSES: Final = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
_SHA40 = re.compile(r"[0-9a-f]{40}")
_SHA64 = re.compile(r"[0-9a-f]{64}")
_REPOSITORY = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
#: ADR 0039 L7 manual-PR adoption: the same two bounded selectors the collector parses from an owner reply.
_OWNER_FAMILY_TAG = re.compile(r"\[family:(DFF-[0-9]{3})\]", re.IGNORECASE)
#: Bounded, linear replacement for ``r"\[test:([^\]]+::[^\]]+)\]"``. The old
#: form backtracked super-linearly on owner-controlled colons without a closing
#: bracket. These limits are part of the evidence contract, not tuning knobs.
OWNER_TEST_PREFIX = "[test:"
MAX_OWNER_TEST_SELECTOR_CHARS = 512
MAX_OWNER_TEST_TAGS = 64
COMMENTS_PAGE_SIZE = 100


def owner_test_selectors(body: str) -> tuple[str, ...]:
    """Return bounded ``[test:<path>::<selector>]`` values in encounter order.

    Scanning only advances forward: each prefix or closing bracket is found at
    most once, oversized/malformed tags are skipped, and both selector length
    and tag count are capped. The caller still compares the exact uppercase
    set against the signed receipt, so a skipped tag can never authorize.
    """

    selectors: list[str] = []
    position = 0
    while len(selectors) < MAX_OWNER_TEST_TAGS:
        bracket = body.find("[", position)
        if bracket < 0:
            break
        if body[bracket : bracket + len(OWNER_TEST_PREFIX)].lower() != OWNER_TEST_PREFIX:
            position = bracket + 1
            continue
        content_start = bracket + len(OWNER_TEST_PREFIX)
        close = body.find("]", content_start)
        if close < 0:
            break
        position = close + 1
        content = body[content_start:close]
        if len(content) > MAX_OWNER_TEST_SELECTOR_CHARS:
            continue
        separator = content.rfind("::")
        if separator <= 0 or separator + 2 >= len(content):
            continue
        selectors.append(content)
    return tuple(selectors)


class ControlRefused(RuntimeError):
    """A control job refused before writing anything. ``code`` is from the closed vocabulary."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class Frozen(ControlRefused):
    """A freeze (``STATE_CORRUPT``, ``STATE_ROLLBACK_SUSPECTED``, ``ANCHOR_INTEGRITY_FAILED``): no automated write."""

    def __init__(self, code: str, message: str) -> None:
        if code not in state.FREEZE_CODES:
            raise ValueError(f"{code} is not a freeze code")
        super().__init__(code, message)


class FactsUnavailable(RuntimeError):
    """An indefinite observation (5xx, 429, timeout, partial response). The step is a no-op."""


# --- repository-pinned configuration --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceHandlingRoot:
    """ADR 0036/0038 public operator root material (hex)."""

    verification_key: str
    verification_key_sha256: str
    genesis_rule_sha256: str


@dataclass(frozen=True, slots=True)
class Configuration:
    repository: str
    repository_id: int
    owner_login: str
    state_keys: Mapping[str, Ed25519PublicKey]
    anchor: state.AnchorPin
    handoff_recipient: X25519PublicKey
    result_recipient: X25519PublicKey
    writer: WriterIdentity
    authorization_verifying_key: str
    prompt_verifying_key: str
    source_handling: SourceHandlingRoot
    #: ADR 0041 F3: the distinct fallback recipient (``X_FB``). Absent → no fallback is ever bound or admitted.
    fallback_handoff_recipient: X25519PublicKey | None = None
    workspace_grant_verifying_key: Ed25519PublicKey | None = None

    @property
    def trust(self) -> state.TrustRoots:
        return state.TrustRoots(state_keys=self.state_keys, repository_id=self.repository_id)


def _missing(message: str) -> ControlRefused:
    return ControlRefused("MISSING_CONFIGURATION", message)


def _field(document: Mapping[str, Any], name: str, kind: type) -> Any:
    value = document.get(name)
    if type(value) is not kind:
        raise _missing(f"trust roots field {name} is missing or malformed")
    return value


def _raw_key(value: object, name: str) -> bytes:
    if not isinstance(value, str) or _SHA64.fullmatch(value) is None:
        raise _missing(f"trust roots key {name} must be 32 bytes of lowercase hex")
    return bytes.fromhex(value)


def trusted_execution_checkout(executing_root: Path, requested: Path | None) -> Path:
    """Accept a legacy checkout argument only as an assertion, never as a selector."""
    root = executing_root.resolve(strict=True)
    if requested is not None and (".." in requested.parts or requested.resolve() != root):
        raise _missing("checkout does not identify the executing repository")
    return root


def load_configuration(checkout: Path) -> Configuration:
    """Read the trust roots pinned in the ``control_sha`` checkout. Unprovisioned → ``MISSING_CONFIGURATION``."""

    path = Path(checkout) / TRUST_ROOTS_PATH
    try:
        document = json.loads(read_scoped_file(path, (checkout,), limit=256 * 1024))
    except (OSError, ValueError):
        raise _missing("the repository-pinned trust roots are absent or unreadable") from None
    if not isinstance(document, dict) or document.get("schema_version") != TRUST_ROOTS_SCHEMA_VERSION:
        raise _missing("the trust roots document has an unknown schema")
    if document.get("provisioned") is not True:
        raise _missing("the GitHub-native Issue agent is not provisioned (S6 owner action)")
    expected = {
        "schema_version",
        "provisioned",
        "repository",
        "repository_id",
        "owner_login",
        "state_keys",
        "anchor",
        "handoff_recipient",
        "result_recipient",
        "writer",
        "authorization_verifying_key",
        "prompt_verifying_key",
        "source_handling",
    }
    if set(document) - {"fallback_handoff_recipient", "workspace_grant_verifying_key"} != expected:
        raise _missing("the trust roots document carries unknown or missing fields")
    workspace_grant_key = None
    if "workspace_grant_verifying_key" in document:
        workspace_grant_key = Ed25519PublicKey.from_public_bytes(
            _raw_key(document["workspace_grant_verifying_key"], "workspace_grant_verifying_key")
        )
    fallback_recipient = None
    if "fallback_handoff_recipient" in document:
        raw = _raw_key(document["fallback_handoff_recipient"], "fallback_handoff_recipient")
        if raw == _raw_key(document["handoff_recipient"], "handoff"):
            raise _missing("the fallback recipient must be distinct from the primary handoff recipient")
        fallback_recipient = X25519PublicKey.from_public_bytes(raw)
    repository = _field(document, "repository", str)
    if _REPOSITORY.fullmatch(repository) is None:
        raise _missing("trust roots repository is malformed")
    repository_id = _field(document, "repository_id", int)
    if repository_id < 1:
        raise _missing("trust roots repository_id must be positive")
    keys = _field(document, "state_keys", list)
    if not keys:
        raise _missing("trust roots must pin at least one K_STATE public key")
    state_keys: dict[str, Ed25519PublicKey] = {}
    for value in keys:
        public = Ed25519PublicKey.from_public_bytes(_raw_key(value, "state_keys"))
        state_keys[state.public_key_id(public)] = public
    anchor = _field(document, "anchor", dict)
    if set(anchor) != {"ruleset_id", "updated_at"} or type(anchor["ruleset_id"]) is not int:
        raise _missing("trust roots anchor must pin exactly a ruleset id and its updated_at")
    if not isinstance(anchor["updated_at"], str) or not anchor["updated_at"]:
        raise _missing("trust roots anchor updated_at is malformed")
    writer = _field(document, "writer", dict)
    if set(writer) != {"login", "name", "email"} or not all(isinstance(v, str) and v for v in writer.values()):
        raise _missing("trust roots writer must be exactly a login, a name and an email")
    for name in ("authorization_verifying_key", "prompt_verifying_key"):
        Ed25519PublicKey.from_public_bytes(_raw_key(document[name], name))
    operator = _field(document, "source_handling", dict)
    if set(operator) != {"verification_key", "verification_key_sha256", "genesis_rule_sha256"}:
        raise _missing("trust roots source_handling must pin exactly its key, key digest and genesis digest")
    for name, value in operator.items():
        _raw_key(value, f"source_handling.{name}")
    if hashlib.sha256(bytes.fromhex(operator["verification_key"])).hexdigest() != operator["verification_key_sha256"]:
        raise _missing("trust roots source_handling key digest does not match its key")
    return Configuration(
        repository=repository,
        repository_id=repository_id,
        owner_login=_field(document, "owner_login", str),
        state_keys=state_keys,
        anchor=state.AnchorPin(ruleset_id=anchor["ruleset_id"], updated_at=anchor["updated_at"]),
        handoff_recipient=X25519PublicKey.from_public_bytes(_raw_key(document["handoff_recipient"], "handoff")),
        result_recipient=X25519PublicKey.from_public_bytes(_raw_key(document["result_recipient"], "result")),
        writer=WriterIdentity(writer["login"], writer["name"], writer["email"]),
        authorization_verifying_key=document["authorization_verifying_key"],
        prompt_verifying_key=document["prompt_verifying_key"],
        source_handling=SourceHandlingRoot(**operator),
        fallback_handoff_recipient=fallback_recipient,
        workspace_grant_verifying_key=workspace_grant_key,
    )


# --- GitHub reads: definitive facts only ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Read:
    status: Literal["ok", "absent", "unknown"]
    value: Any = None
    #: Sanitized, non-secret description of an ``unknown`` read. Never part of equality or of any decision.
    diagnostic: str | None = field(default=None, compare=False)


class GitHub(Protocol):
    def get(self, path: str) -> Read: ...

    def download_artifact(self, artifact_id: int) -> Read: ...

    def dispatch(self, workflow_file: str, inputs: Mapping[str, str]) -> bool: ...

    def reply(self, path: str, body: Mapping[str, Any]) -> Read: ...

    def graphql(self, query: str, variables: Mapping[str, Any]) -> Read: ...


def definitive(read: Read) -> Any:
    """``ok`` → the value, ``absent`` → ``None``; anything indefinite stops the step."""

    if read.status == "ok":
        return read.value
    if read.status == "absent":
        return None
    detail = f" [{read.diagnostic}]" if read.diagnostic else ""
    raise FactsUnavailable(f"an observation was indefinite{detail}")


Opener = Callable[[urllib.request.Request, float], Any]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _default_opener(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


#: Bounded retry of a transient read: at most this many attempts, with exponential backoff capped per wait.
GET_MAX_ATTEMPTS: Final = 3
_GET_BACKOFF_SECONDS: Final = 1.0
_GET_MAX_WAIT_SECONDS: Final = 30.0
_RATE_HEADERS: Final = ("retry-after", "x-ratelimit-remaining", "x-ratelimit-limit", "x-ratelimit-reset")
_NUMERIC: Final = re.compile(r"[0-9]{1,12}")
_TRANSIENT: Final = frozenset({"transport_failure", "server_error", "rate_limited"})


def _rate_headers(raw: Any) -> Mapping[str, str]:
    """Only the numeric rate-limit headers are kept; nothing else from a response is ever surfaced."""

    lowered = {str(name).lower(): value for name, value in raw.items()} if raw else {}
    kept: dict[str, str] = {}
    for name in _RATE_HEADERS:
        value = lowered.get(name)
        if isinstance(value, str) and _NUMERIC.fullmatch(value.strip()):
            kept[name] = value.strip()
    return kept


def _failure_category(status: int, headers: Mapping[str, str]) -> str:
    if status == 0:
        return "transport_failure"
    if status == 429 or (status == 403 and ("retry-after" in headers or headers.get("x-ratelimit-remaining") == "0")):
        return "rate_limited"
    if status in (401, 403):
        return "authentication_or_permission"
    if status >= 500:
        return "server_error"
    return "unexpected_status"


def _retry_delay(category: str, headers: Mapping[str, str], attempts: int) -> float | None:
    """Seconds to wait before another attempt, or ``None`` when the failure is not demonstrably transient."""

    backoff = min(_GET_BACKOFF_SECONDS * 2 ** (attempts - 1), _GET_MAX_WAIT_SECONDS)
    if category in ("transport_failure", "server_error"):
        return backoff
    if category == "rate_limited":
        if "retry-after" in headers:
            wait = float(headers["retry-after"])
        elif headers.get("x-ratelimit-reset"):
            wait = float(headers["x-ratelimit-reset"]) - time.time()
        else:
            return None
        # A limit that resets beyond the wait cap is a stop condition, never a long sleep inside a job.
        return max(wait, backoff) if wait <= _GET_MAX_WAIT_SECONDS else None
    return None


def _diagnostic(path: str, category: str, status: int, headers: Mapping[str, str], attempts: int) -> str:
    parts = [
        "operation=github_get",
        f"endpoint={path.split('?', 1)[0]}",
        f"category={category}",
        f"http={status if status else 'none'}",
        f"retryable={'true' if category in _TRANSIENT else 'false'}",
        f"attempts={attempts}",
    ]
    for name in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset", "retry-after"):
        if name in headers:
            parts.append(f"{name.removeprefix('x-')}={headers[name]}")
    return " ".join(parts)


class GitHubRest:
    """Authenticated REST reads (anonymous reads were proven CDN-stale in S0). The token never leaves headers."""

    API = "https://api.github.com"

    def __init__(
        self,
        repository: str,
        token: str | None,
        *,
        opener: Opener | None = None,
        timeout: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """``token=None`` is an anonymous client for the role jobs whose ``GITHUB_TOKEN`` is ``{}``."""

        if _REPOSITORY.fullmatch(repository) is None or token == "":
            raise _missing("a repository and, when authenticated, a non-empty token are required")
        self.repository = repository
        self._token = token
        self._open = opener or _default_opener
        self._timeout = timeout
        self._sleep = sleep

    def _request(self, method: str, url: str, body: bytes | None = None, *, auth: bool = True) -> tuple[int, bytes]:
        status, payload, _headers = self._exchange(method, url, body, auth=auth)
        return status, payload

    def _exchange(
        self, method: str, url: str, body: bytes | None = None, *, auth: bool = True
    ) -> tuple[int, bytes, Mapping[str, str]]:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if auth and self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with self._open(request, self._timeout) as response:
                return int(response.status), response.read(MAX_ARTIFACT_BYTES + 1), {}
        except urllib.error.HTTPError as error:
            location = error.headers.get("Location") if error.headers else None
            if error.code in (301, 302, 303, 307, 308) and location:
                return error.code, location.encode(), {}
            return error.code, b"", _rate_headers(error.headers)
        except (urllib.error.URLError, TimeoutError, OSError):
            return 0, b"", {}

    def get(self, path: str) -> Read:
        """One repository-scoped read. Only demonstrably transient failures are retried, boundedly.

        A retry never changes what an indefinite answer means: after the last attempt the read is ``unknown``
        and carries a sanitized diagnostic (operation, endpoint, failure category, status, retryability).
        """

        if not path.startswith("/repos/"):
            raise ValueError("only repository-scoped reads are allowed")
        attempts = 0
        while True:
            attempts += 1
            status, body, headers = self._exchange("GET", self.API + path)
            if status == 404:
                return Read("absent")
            category: str | None = None
            value: Any = None
            if status == 200:
                if len(body) > MAX_ARTIFACT_BYTES:
                    category = "oversize_response"
                else:
                    try:
                        value = json.loads(body)
                    except ValueError:
                        category = "malformed_response"
            else:
                category = _failure_category(status, headers)
            if category is None:
                return Read("ok", value)
            delay = _retry_delay(category, headers, attempts)
            if delay is None or attempts >= GET_MAX_ATTEMPTS:
                return Read("unknown", diagnostic=_diagnostic(path, category, status, headers, attempts))
            self._sleep(delay)

    def download_archive(self, artifact_id: int) -> Read:
        """Existing authenticated bounded archive read, before any member decoding."""
        status, body = self._request("GET", f"{self.API}/repos/{self.repository}/actions/artifacts/{artifact_id}/zip")
        if status == 404 or status == 410:
            return Read("absent")
        if status in (302, 307):
            location = body.decode()
            if urllib.parse.urlsplit(location).scheme != "https":
                return Read("unknown")
            status, body = self._request("GET", location, auth=False)  # signed blob URL: never send the token
        if status != 200 or len(body) > MAX_ARTIFACT_BYTES:
            return Read("unknown")
        return Read("ok", body)

    def download_artifact(self, artifact_id: int) -> Read:
        result = self.download_archive(artifact_id)
        if result.status != "ok":
            return result
        body = result.value
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                members = archive.infolist()
                if len(members) != 1 or members[0].file_size > MAX_ARTIFACT_BYTES:
                    return Read("ok", None)  # definitive but not a single-file artifact: refused by the caller
                return Read("ok", archive.read(members[0]))
        except zipfile.BadZipFile:
            return Read("unknown")

    def job_log(self, job_id: int) -> Read:
        """ADR 0039 L9: one Actions job log as bounded text. The signed blob URL never receives the token."""

        if type(job_id) is not int or job_id < 1:
            raise ValueError("a job log is read by its exact positive job id")
        status, body = self._request("GET", f"{self.API}/repos/{self.repository}/actions/jobs/{job_id}/logs")
        if status in (404, 410):
            return Read("absent")
        if status in (302, 307):
            location = body.decode()
            if urllib.parse.urlsplit(location).scheme != "https":
                return Read("unknown")
            status, body = self._request("GET", location, auth=False)
        if status != 200 or len(body) > MAX_ARTIFACT_BYTES:
            return Read("unknown")
        return Read("ok", body.decode("utf-8", errors="replace"))

    def dispatch(self, workflow_file: str, inputs: Mapping[str, str]) -> bool:
        body = json.dumps({"ref": "main", "inputs": dict(inputs)}).encode()
        url = f"{self.API}/repos/{self.repository}/actions/workflows/{workflow_file}/dispatches"
        status, _ = self._request("POST", url, body)
        return status == 204

    def reply(self, path: str, body: Mapping[str, Any]) -> Read:
        """Post one pull-request comment. The only write this control domain performs on a pull request."""

        if not path.startswith("/repos/"):
            raise ValueError("only repository-scoped writes are allowed")
        status, payload = self._request("POST", self.API + path, json.dumps(dict(body), sort_keys=True).encode("utf-8"))
        if status in (404, 410, 422):
            return Read("absent")
        if status not in (200, 201) or len(payload) > MAX_ARTIFACT_BYTES:
            return Read("unknown")
        try:
            return Read("ok", json.loads(payload))
        except ValueError:
            return Read("unknown")

    def graphql(self, query: str, variables: Mapping[str, Any]) -> Read:
        """One GraphQL mutation or query. Used only for the exact-thread resolve (RD-6)."""

        body = json.dumps({"query": query, "variables": dict(variables)}).encode("utf-8")
        status, payload = self._request("POST", f"{self.API}/graphql", body)
        if status != 200 or len(payload) > MAX_ARTIFACT_BYTES:
            return Read("unknown")
        try:
            envelope = json.loads(payload)
        except ValueError:
            return Read("unknown")
        return Read("ok", envelope.get("data")) if not envelope.get("errors") else Read("unknown")


# --- provenance and anchor ------------------------------------------------------------------------------


def run_provenance(github: GitHub, configuration: Configuration) -> state.ProvenanceCheck:
    """A record is valid only if attempt 1 of a trusted ``main`` run of an allowlisted job wrote it (AT-44).

    Run metadata is memoized within this job only, never persisted as authority. An absent run is a
    definitive negative; an indefinite read raises :class:`FactsUnavailable` (a no-op, never a freeze).
    """

    memo: dict[int, Any] = {}

    def check(recorded_by: Mapping[str, Any], _record: Mapping[str, Any]) -> bool:
        workflow = WRITERS.get(recorded_by["workflow_path"])
        if workflow is None or recorded_by["job"] not in workflow.jobs.get(recorded_by["role"], frozenset()):
            return False
        if recorded_by["run_attempt"] != 1:
            return False
        run_id = recorded_by["run_id"]
        if run_id not in memo:
            memo[run_id] = definitive(github.get(f"/repos/{configuration.repository}/actions/runs/{run_id}/attempts/1"))
        run = memo[run_id]
        if not isinstance(run, Mapping):
            return False
        if recorded_by["workflow_path"] == RECONCILE_WORKFLOW and run.get("event") == "workflow_run":
            if recorded_by["job"] != "resolve-finding" or recorded_by["role"] != "reconcile":
                return False
        return (
            run.get("id") == run_id
            and run.get("run_attempt") == 1
            and run.get("path") == recorded_by["workflow_path"]
            and run.get("event") in workflow.events
            and run.get("head_branch") == "main"
            and run.get("head_sha") == recorded_by["head_sha"]
            and (run.get("repository") or {}).get("id") == configuration.repository_id
            and (run.get("head_repository") or {}).get("id") == configuration.repository_id
        )

    return check


def require_anchor_ruleset(github: GitHub, configuration: Configuration, ref: str) -> None:
    """Verify the pinned namespace ruleset before the first creation of a ledger ref.

    This deliberately does not assert branch-applied rules: GitHub cannot report those for a ref that does
    not exist yet.  Callers must prove the ref is absent before creation and call ``require_anchor``
    immediately after the first write.
    """

    if not ref.startswith(state.LEDGER_REF_PREFIX):
        raise ValueError("the anchor covers only the state namespace")
    repository = configuration.repository
    ruleset = definitive(github.get(f"/repos/{repository}/rulesets/{configuration.anchor.ruleset_id}"))
    try:
        state.verify_anchor_ruleset(configuration.anchor, ruleset if isinstance(ruleset, Mapping) else None)
    except state.AnchorIntegrityError as error:
        raise Frozen("ANCHOR_INTEGRITY_FAILED", str(error)) from None


def require_anchor(github: GitHub, configuration: Configuration, ref: str) -> None:
    """ADR 0037 D2a: authenticated reads of the pinned ruleset and of the rules applied to ``ref``."""

    if not ref.startswith(state.LEDGER_REF_PREFIX):
        raise ValueError("the anchor covers only the state namespace")
    branch = ref.removeprefix("refs/heads/")
    repository = configuration.repository
    ruleset = definitive(github.get(f"/repos/{repository}/rulesets/{configuration.anchor.ruleset_id}"))
    rules = definitive(github.get(f"/repos/{repository}/rules/branches/{urllib.parse.quote(branch, safe='/')}"))
    try:
        state.verify_anchor_integrity(
            configuration.anchor,
            ruleset if isinstance(ruleset, Mapping) else None,
            rules if isinstance(rules, list) else [],
        )
    except state.AnchorIntegrityError as error:
        raise Frozen("ANCHOR_INTEGRITY_FAILED", str(error)) from None


def load_ledger(
    store: state.GitLedgerStore, configuration: Configuration, provenance: state.ProvenanceCheck, issue: int
) -> tuple[str | None, state.LedgerView]:
    try:
        head, entries = store.read(issue)
        view = state.verify_chain(
            [entry.record for entry in entries],
            repository_id=configuration.repository_id,
            issue_number=issue,
            trust=configuration.trust,
            provenance=provenance,
            indexes=[entry.index for entry in entries],
        )
    except state.LedgerCorruptError as error:
        raise Frozen("STATE_CORRUPT", str(error)) from None
    except state.LedgerError:
        raise FactsUnavailable("the ledger could not be read") from None
    return head, view


# --- observation ----------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Observation:
    facts: state.Facts
    executor_job_id: int | None = None
    receipt_run_id: int | None = None
    result_ciphertext: bytes | None = None
    pull_request: Mapping[str, Any] | None = None
    preflight_run_id: int | None = None


def _attempt(view: state.AuthorizationView, stage: str) -> int:
    return (view.resume_attempts or {}).get(stage, 0) + 1


def outcome_artifact_name(authorization_id: str, stage: str, attempt: int) -> str:
    """The plain (digest-only) receipt or refusal a trusted validator or publisher step uploads."""

    if stage not in state.RESUME_STAGES or type(attempt) is not int or attempt < 1:
        raise ValueError("unknown stage or attempt")
    return f"hunter-ia-{stage}-{state.authorization_digest(authorization_id)}-{attempt}"


def _owning_run(view: state.AuthorizationView) -> int:
    pending = view.pending_resume
    if pending is not None and pending["bound_run_id"] is not None:
        return int(pending["bound_run_id"])
    # A transition consumes pending_resume. The signed, append-only resume binding
    # remains authoritative for downstream validation and publication; never fall
    # back to the primary authorization run after a fallback result was bound.
    for record in reversed(view.records):
        if record["kind"] == "resume_bound":
            return int(record["evidence"]["run_id"])
    return int(view.binding("authorize_run_id"))


def _job(github: GitHub, repository: str, run_id: int, name: str) -> tuple[Mapping[str, Any] | None, bool]:
    """``(job, run_completed)`` for one job of one run; absence of the job is definitive only once the run ended."""

    run = definitive(github.get(f"/repos/{repository}/actions/runs/{run_id}"))
    jobs = definitive(github.get(f"/repos/{repository}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"))
    if not isinstance(run, Mapping) or not isinstance(jobs, Mapping) or not isinstance(jobs.get("jobs"), list):
        raise FactsUnavailable("run or job listing missing")
    if jobs.get("total_count") != len(jobs["jobs"]):
        raise FactsUnavailable("partial job listing")
    matches = [job for job in jobs["jobs"] if isinstance(job, Mapping) and job.get("name") == name]
    if len(matches) > 1:
        raise FactsUnavailable("duplicate job names")
    return (matches[0] if matches else None), run.get("status") == "completed"


def _artifact_fact(item: Mapping[str, Any]) -> state.ArtifactFact:
    return state.ArtifactFact(
        artifact_id=int(item["id"]),
        name=str(item["name"]),
        digest=str(item.get("digest") or ""),
        size=int(item.get("size_in_bytes", 0)),
        expired=bool(item.get("expired")),
    )


def _named_artifacts(github: GitHub, repository: str, run_id: int, name: str) -> tuple[state.ArtifactFact, ...]:
    query = urllib.parse.urlencode({"name": name, "per_page": 100})
    listing = definitive(github.get(f"/repos/{repository}/actions/runs/{run_id}/artifacts?{query}"))
    if not isinstance(listing, Mapping) or not isinstance(listing.get("artifacts"), list):
        raise FactsUnavailable("artifact listing missing")
    if listing.get("total_count") != len(listing["artifacts"]):
        raise FactsUnavailable("partial artifact listing")
    return tuple(_artifact_fact(item) for item in listing["artifacts"] if item.get("name") == name)


def _single_json(github: GitHub, artifact: state.ArtifactFact) -> Mapping[str, Any] | None:
    content = definitive(github.download_artifact(artifact.artifact_id))
    if content is None:
        return None
    try:
        document = json.loads(content)
    except ValueError:
        return None
    return document if isinstance(document, dict) else None


def _stage_outcome(
    github: GitHub, configuration: Configuration, view: state.AuthorizationView, stage: str
) -> tuple[Mapping[str, Any] | None, int | None]:
    """The trusted stage outcome of the current attempt, from the run that owns it (never another run)."""

    run_id = _owning_run(view)
    name = outcome_artifact_name(view.authorization_id, stage, _attempt(view, stage))
    found = _named_artifacts(github, configuration.repository, run_id, name)
    if len(found) != 1 or found[0].expired:
        return None, None
    return _single_json(github, found[0]), run_id


def _ruff_receipt_conforms(receipt: Mapping[str, Any], result: Mapping[str, Any]) -> bool:
    """ADR 0039 L10: the refusal names the bound result and carries closed findings matching their digest."""

    group = receipt.get("ruff_failure")
    return (
        isinstance(group, Mapping)
        and set(group) == {"result_sha256", "diagnostics_sha256", "diagnostics"}
        and group["result_sha256"] == result["result_plaintext_sha256"]
        and state.ruff_diagnostics_conform(group["diagnostics"])
        and group["diagnostics_sha256"] == state.ruff_diagnostics_digest(group["diagnostics"])
    )


def _receipt_matches(view: state.AuthorizationView, receipt: Mapping[str, Any]) -> bool:
    bound, result = view.evidence[state.AUTHORIZED], view.evidence[state.RESULT_BOUND]
    common = (
        receipt.get("schema_version") == RECEIPT_SCHEMA_VERSION
        and receipt.get("authorization_id") == view.authorization_id
        and receipt.get("execution_id") == view.execution_id
        and receipt.get("ciphertext_sha256") == result["result_artifact"]["ciphertext_sha256"]
    )
    if not common:
        return False
    if receipt.get("verdict") == "REFUSED":
        if receipt.get("code") == state.VALIDATOR_RECOVERY_TRIGGER:
            return set(receipt) == {*_REFUSAL_FIELDS, "ruff_failure"} and _ruff_receipt_conforms(receipt, result)
        return set(receipt) == {*_REFUSAL_FIELDS} and receipt.get("code") in state.VALIDATION_REFUSAL_CODES
    if not (
        receipt.get("verdict") == "PASS"
        and set(receipt) == _RECEIPT_FIELDS | ({"remediation"} if "remediation" in bound else set())
        and receipt.get("result_sha256") == result["result_plaintext_sha256"]
        and receipt.get("base_sha") == bound["base_sha"]
        and receipt.get("task_scope_sha256") == bound["task_scope_sha256"]
        and all(_SHA40.fullmatch(str(receipt.get(f))) for f in ("tree_sha", "unsigned_commit_sha"))
        and all(_SHA64.fullmatch(str(receipt.get(f))) for f in ("validation_definition", "toolchain_sha256"))
    ):
        return False
    if "remediation" not in bound:
        return "remediation" not in receipt  # the Issue path can never carry a remediation proof
    group = receipt.get("remediation")
    if not isinstance(group, Mapping):
        return False
    proven = group.get("proven_finding_ids")
    return (
        group.get("bound_head_sha") == bound["base_sha"] == bound["remediation"]["bound_head_sha"]
        and group.get("finding_ids") == bound["remediation"]["finding_ids"]
        and isinstance(proven, list)
        and set(proven) <= set(bound["remediation"]["finding_ids"])
        and len(proven) == len(set(proven))
        and group.get("regression_tests") == sorted(set(group.get("regression_tests") or []))
        and _SHA64.fullmatch(str(group.get("promotion_sha256"))) is not None
        and bool(proven) == (group.get("disposition") is not None)
    )


_REFUSAL_FIELDS: Final = ("schema_version", "authorization_id", "execution_id", "ciphertext_sha256", "verdict", "code")
_RECEIPT_FIELDS: Final = frozenset(
    {
        "schema_version",
        "authorization_id",
        "execution_id",
        "ciphertext_sha256",
        "result_sha256",
        "tree_sha",
        "unsigned_commit_sha",
        "base_sha",
        "task_scope_sha256",
        "validation_definition",
        "toolchain_sha256",
        "verdict",
    }
)


def _unsigned_commit_sha(payload: str) -> str:
    data = payload.encode("utf-8")
    return hashlib.sha1(b"commit %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def lineage_branch_unpublished(bound: Mapping[str, Any], remote_head: str | None) -> bool:
    """ADR 0039 L4/L9: a remediation's branch already exists at its bound head before the fast-forward.

    That head therefore means "not yet published" (a bounded publication resume), never a foreign head and
    never ``REMOTE_BRANCH_CONFLICT``. The Issue path creates its branch, so it never has such a head.
    """

    lineage = bound.get("remediation") is not None or bound.get("preflight_recovery") is not None
    return lineage and remote_head is not None and remote_head == bound.get("base_sha")


def remote_head_conforms(
    commit: Mapping[str, Any], view: state.AuthorizationView, configuration: Configuration
) -> bool:
    """T4: exactly one verified commit over ``base_sha`` whose unsigned form is the validated commit."""

    bound, validated = view.evidence[state.AUTHORIZED], view.evidence[state.VALIDATED]
    body = commit.get("commit") if isinstance(commit.get("commit"), Mapping) else {}
    verification = body.get("verification") if isinstance(body.get("verification"), Mapping) else {}
    parents = [p.get("sha") for p in commit.get("parents") or [] if isinstance(p, Mapping)]
    payload = verification.get("payload")
    return (
        parents == [bound["base_sha"]]
        and (body.get("tree") or {}).get("sha") == validated["tree_sha"]
        and verification.get("verified") is True
        and verification.get("reason") == "valid"
        and isinstance(payload, str)
        and _unsigned_commit_sha(payload) == validated["unsigned_commit_sha"]
        and (commit.get("author") or {}).get("login") == configuration.writer.login
        and (commit.get("committer") or {}).get("login") == configuration.writer.login
    )


def _pull_requests(github: GitHub, configuration: Configuration, branch: str) -> list[Mapping[str, Any]]:
    owner = configuration.repository.split("/")[0]
    query = urllib.parse.urlencode({"state": "open", "head": f"{owner}:{branch}", "per_page": 100})
    listing = definitive(github.get(f"/repos/{configuration.repository}/pulls?{query}"))
    if not isinstance(listing, list):
        raise FactsUnavailable("pull request listing missing")
    return [pr for pr in listing if isinstance(pr, Mapping) and (pr.get("head") or {}).get("ref") == branch]


@dataclass(frozen=True, slots=True)
class RemediationCandidate:
    """One lifecycle-created pull request that ADR 0039 L4 accepts for finding-driven remediation.

    ``bound_head_sha`` is the pull request's head *as observed now*: the fast-forward lease the remediation
    authorization will be signed against. Nothing here is a belief about the future; every field is a GitHub
    fact or a verified anchored-ledger fact.
    """

    pull_request_number: int
    branch: str
    bound_head_sha: str
    parent_authorization_id: str
    findings: tuple[Mapping[str, Any], ...]
    attempts: tuple[int, ...]


def _verified_sonar_duplication_failure(github: GitHub, repository: str, head: str) -> bool:
    """Only the official Sonar app's failed exact-head check authorizes a sensor remediation.

    Signed knowledge supplies the path/claim, never the execution authority. An
    unavailable or ambiguous check list fails closed, without a speculative retry.
    """
    try:
        payload = definitive(github.get(f"/repos/{repository}/commits/{head}/check-runs?per_page=100"))
    except FactsUnavailable:
        return False
    if not isinstance(payload, Mapping) or type(payload.get("total_count")) is not int:
        return False
    checks = payload.get("check_runs")
    if not isinstance(checks, list) or payload["total_count"] != len(checks):
        return False
    matches = [
        run
        for run in checks
        if isinstance(run, Mapping)
        and run.get("name") == "SonarCloud Code Analysis"
        and isinstance(run.get("app"), Mapping)
        and run["app"].get("slug") == "sonarqubecloud"
        and run.get("head_sha") == head
    ]
    return len(matches) == 1 and matches[0].get("conclusion") == "failure"


def eligible_remediation(
    github: GitHub,
    configuration: Configuration,
    view: state.LedgerView,
    known: knowledge.KnowledgeView,
    issue: int,
    *,
    trusted_reviewers: frozenset[str] = frozenset(),
) -> RemediationCandidate | None:
    """ADR 0039 L4 (RD-4/RD-5): the one eligible remediation for this Issue, or ``None``.

    Every condition is a definitive observation or a verified ledger fact, and any missing, malformed or
    indefinite one yields ``None`` rather than a guess. The owner's label is the standing consent, so it is
    read by the caller from the live Issue; this function enforces the rest.
    """

    if view.active is not None:
        return None  # a remediation is dispatched only when no authorization for this Issue is active
    completed = {
        authorization.binding("execution_branch"): authorization
        for authorization in view.authorizations.values()
        if authorization.state == state.COMPLETED
    }
    if not completed:
        return None
    prefix = f"issue-{issue}-"
    listing = definitive(github.get(f"/repos/{configuration.repository}/pulls?state=open&per_page=100"))
    if not isinstance(listing, list):
        raise FactsUnavailable("open pull request listing missing")
    branches = {
        str((pull.get("head") or {}).get("ref")): pull
        for pull in listing
        if isinstance(pull, Mapping) and str((pull.get("head") or {}).get("ref") or "").startswith(prefix)
    }
    if len(branches) != 1:
        return None  # zero, or an ambiguous pair: never guess which pull request to remediate
    branch, pull = next(iter(branches.items()))
    parent = completed.get(branch)
    if parent is None:
        return None  # not a lifecycle-created branch with a completed authorization behind it
    head = (pull.get("head") or {}).get("sha")
    number = pull.get("number")
    if not isinstance(head, str) or _SHA40.fullmatch(head) is None or type(number) is not int:
        return None
    published = parent.evidence.get(state.PUBLISHED)
    if published is None or published.get("head_sha") != head:
        return None  # the branch moved since completion; the reviewed head is no longer the published one
    if known.remediations_for_pr(number) >= knowledge.MAX_REMEDIATIONS_PER_PR:
        return None  # the per-pull-request budget is exhausted; the finding stays known and unresolved
    selected: list[Mapping[str, Any]] = []
    attempts: list[int] = []
    for identity, item in sorted(known.findings.items()):
        if item.pull_request_number != number or not item.open or item.proven is not None:
            continue
        # Ingestion is reviewer-independent, execution authority is not.
        # Missing trusted reviewer configuration fails closed.
        provider = item.ingested["provenance"].get("provider")
        sonar_duplication = (
            provider == "sonar"
            and item.ingested["provenance"].get("reviewer") == "sonarqube-cloud"
            and str(item.ingested["provenance"].get("source_issue_key", "")).startswith("duplication-")
            and str(item.ingested["claim"]).startswith("sonar new-code duplication gate failed:")
        )
        if sonar_duplication:
            if not _verified_sonar_duplication_failure(github, configuration.repository, head):
                continue
        elif str(item.ingested["provenance"]["reviewer"]).lower().removesuffix("[bot]") not in {
            name.lower().removesuffix("[bot]") for name in trusted_reviewers
        }:
            continue
        classification = item.classification
        if classification is not None and classification["outcome"] == "ambiguous":
            continue  # an ambiguous finding needs a human disposition, never a guessed family
        if item.ingested["provenance"]["reviewed_head_sha"] != head:
            continue  # ADR 0039 L4: only a finding observed at the pull request's current head
        attempt = len(item.remediations) + 1
        if attempt > knowledge.MAX_REMEDIATIONS_PER_FINDING:
            continue  # the per-finding budget is exhausted
        selected.append({"finding_id": identity, "path": item.path, "claim": item.ingested["claim"]})
        attempts.append(attempt)
    if not selected:
        return None
    return RemediationCandidate(
        number,
        branch,
        head,
        parent.authorization_id,
        tuple(selected[:MAX_REMEDIATION_FINDINGS]),
        tuple(attempts[:MAX_REMEDIATION_FINDINGS]),
    )


#: ADR 0039 L4: the only workflow input a remediation dispatch carries. It is the K_AUTH-signed authorization
#: document itself -- public Issue claims, public reviewer claims and digests, never a prompt or a source byte
#: -- and ``authorize`` refuses it unless the issuer signature verifies against the pinned public key.
REMEDIATION_DISPATCH_INPUT: Final = "remediation_authorization"


def dispatch_remediation(github: GitHub, candidate: RemediationCandidate, document: bytes) -> bool:
    """Dispatch the lifecycle for one eligible remediation through the unchanged trigger workflow.

    There is no second orchestrator: the very same jobs, environments and secrets run, and the very same
    ``authorize`` composition verifies the signature and claims the authorization. A dispatch that is lost is
    recovered by the next reconcile pass, which recomputes the identical authorization identity and loses the
    CAS in ``authorize`` instead of minting a second one.
    """

    return github.dispatch(
        Path(LIFECYCLE_WORKFLOW).name,
        {REMEDIATION_DISPATCH_INPUT: base64.b64encode(document).decode("ascii")},
    )


# --- ADR 0039 L9: recovery from a verified deterministic Pre-PR Preflight test failure ---------------------

#: The authoritative preflight job and the one step whose failure may be recovered automatically.
PREFLIGHT_JOB_NAME: Final = "Hunter Pre-PR Preflight"
PREFLIGHT_RECOVERABLE_STEP: Final = "Run shared deterministic preflight"
#: Every gate the shared preflight runs before Pytest. A recovery needs each one to have printed PASS: a failure
#: of any of them (security, artifact, prevention, lint, format, type) is never retried by a model.
PREFLIGHT_REQUIRED_PASSES: Final = frozenset(
    {"Architecture Index Guard", "Artifact Guard", "Defect Prevention Guard", "Ruff", "Black", "Mypy"}
)
_LOG_TIMESTAMP = re.compile(r"^\ufeff?[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z ?")
_GATE_PASS = re.compile(r"\[Hunter Pre-PR\] PASS: (.+)")
_GATE_FAIL = re.compile(r"\[Hunter Pre-PR\] FAIL: (.+)")
_PYTEST_SUMMARY = re.compile(r"=+ (.+) in [0-9.]+s(?: \([0-9:]+\))? =+")
_PYTEST_FAILED = re.compile(r"FAILED (\S+)(?: - (.*))?")
_SUMMARY_FAILED = re.compile(r"(?:^|, )([0-9]+) failed(?:,|$)")
_SUMMARY_ERRORS = re.compile(r"(?:^|, )[0-9]+ errors?(?:,|$)")


@dataclass(frozen=True, slots=True)
class PreflightFailureClass:
    """The trusted classification of one failed authoritative preflight job (ADR 0039 L9).

    ``kind`` is ``deterministic_test_failure`` (recoverable), ``gate_failure`` (a non-test gate: never retried),
    or ``unknown`` (anything incomplete, ambiguous or inconsistent: fail closed). Only the first carries tests.
    """

    kind: Literal["deterministic_test_failure", "gate_failure", "unknown"]
    failed_tests: tuple[Mapping[str, str], ...] = ()
    reason: str = ""


def _sanitized_reason(text: str | None) -> str:
    printable = "".join(character for character in (text or "") if " " <= character <= "~").strip()
    return (printable or "failed")[:200]


def classify_preflight_log(text: str) -> PreflightFailureClass:
    """ADR 0039 L9: classify a failed shared-preflight job log, failing closed on anything unexpected.

    The log is untrusted data. It may only *narrow* what is recoverable: every gate marker the trusted preflight
    prints must be present and consistent, the only failure must be Pytest's ordinary test-failure exit (1), the
    pytest summary must report failures and no errors, and the parsed ``FAILED`` node ids must match the summary's
    count exactly. The extracted node ids and one-line reasons are bounded public facts that reach the model only
    as untrusted task text; they never choose a command, a path, a branch, a credential or a permission.
    """

    passes: set[str] = set()
    fails: list[str] = []
    summaries: list[str] = []
    failed: dict[str, str] = {}
    for raw in text.splitlines():
        line = _LOG_TIMESTAMP.sub("", raw, count=1).rstrip()
        if (match := _GATE_PASS.fullmatch(line)) is not None:
            passes.add(match.group(1))
        elif (match := _GATE_FAIL.fullmatch(line)) is not None:
            fails.append(match.group(1))
        elif (match := _PYTEST_SUMMARY.fullmatch(line)) is not None:
            summaries.append(match.group(1))
        elif (match := _PYTEST_FAILED.fullmatch(line)) is not None:
            identity = match.group(1)
            if PREFLIGHT_TEST_ID_PATTERN.fullmatch(identity) is None:
                return PreflightFailureClass("unknown", reason="a failed test id is outside the ledger vocabulary")
            failed.setdefault(identity, _sanitized_reason(match.group(2)))
    for item in fails:
        gate = next((name for name in sorted(PREFLIGHT_REQUIRED_PASSES) if item.startswith(f"{name} ")), None)
        if gate is not None:
            return PreflightFailureClass("gate_failure", reason=f"non-test gate failed: {gate}")
    if not PREFLIGHT_REQUIRED_PASSES <= passes:
        return PreflightFailureClass("unknown", reason="the preflight gate sequence is incomplete")
    if fails != ["Pytest exited 1"]:
        return PreflightFailureClass("unknown", reason="the only failure is not an ordinary Pytest test failure")
    if len(summaries) != 1:
        return PreflightFailureClass("unknown", reason="the pytest summary is missing or duplicated")
    summary = summaries[0]
    counted = _SUMMARY_FAILED.search(summary)
    if counted is None or _SUMMARY_ERRORS.search(summary) is not None:
        return PreflightFailureClass("unknown", reason="the pytest summary reports errors or no failures")
    if int(counted.group(1)) != len(failed) or not 1 <= len(failed) <= MAX_PREFLIGHT_FAILED_TESTS:
        return PreflightFailureClass("unknown", reason="the failed tests do not match the pytest summary")
    tests = tuple({"test_id": identity, "reason": failed[identity]} for identity in sorted(failed))
    return PreflightFailureClass("deterministic_test_failure", tests, "deterministic test failure")


@dataclass(frozen=True, slots=True)
class PreflightRecoveryCandidate:
    """One verified, recoverable failed candidate (ADR 0039 L9). Every field is a GitHub or ledger fact."""

    branch: str
    bound_head_sha: str
    parent_authorization_id: str
    attempt: int
    run_id: int
    run_attempt: int
    job_id: int
    failed_tests: tuple[Mapping[str, str], ...]


#: The lifecycle jobs that run a model. A recovery never reached execution only if every one of them was skipped.
EXECUTION_JOB_NAMES: Final = frozenset({"execute", "execute-fallback"})


def execution_never_scheduled(github: GitHub, configuration: Configuration, item: state.AuthorizationView) -> bool:
    """Issue #716: whether the run that authorized ``item`` provably never started an execution job.

    The run is the one the signed AUTHORIZED record binds (``authorize_run_id``). It must be this repository's
    completed lifecycle run, and in every one of its attempts the complete job listing must hold exactly one
    ``execute`` job, and every execution job must be completed and skipped. Anything else is ``False`` (the
    recovery counts as executed); an unreadable fact raises :class:`FactsUnavailable`.
    """

    run_id = item.evidence[state.AUTHORIZED].get("authorize_run_id")
    if type(run_id) is not int or run_id < 1:
        return False
    base = f"/repos/{configuration.repository}/actions/runs/{run_id}"
    run = definitive(github.get(base))
    if not isinstance(run, Mapping):
        raise FactsUnavailable("the authorizing run is not observable")
    attempts = run.get("run_attempt")
    if (
        run.get("id") != run_id
        or run.get("path") != LIFECYCLE_WORKFLOW
        or (run.get("repository") or {}).get("id") != configuration.repository_id
        or run.get("status") != "completed"
        or type(attempts) is not int
        or not 1 <= attempts <= 100
    ):
        return False
    for attempt in range(1, attempts + 1):
        listing = definitive(github.get(f"{base}/attempts/{attempt}/jobs?per_page=100"))
        jobs = listing.get("jobs") if isinstance(listing, Mapping) else None
        if not isinstance(jobs, list) or not isinstance(listing, Mapping):
            raise FactsUnavailable("the authorizing run's jobs are not observable")
        if listing.get("total_count") != len(jobs):
            return False  # an incomplete listing cannot prove an absence
        executions = [job for job in jobs if isinstance(job, Mapping) and job.get("name") in EXECUTION_JOB_NAMES]
        if [job.get("name") for job in executions].count("execute") != 1:
            return False
        if any(job.get("status") != "completed" or job.get("conclusion") != "skipped" for job in executions):
            return False
    return True


def eligible_preflight_recovery(
    github: GitHub,
    configuration: Configuration,
    view: state.LedgerView,
    issue: int,
    *,
    job_log: Callable[[int], Read],
) -> PreflightRecoveryCandidate | PreflightFailureClass | None:
    """ADR 0039 L9: the one recoverable failed candidate of this Issue, its non-recoverable class, or ``None``.

    ``None`` means there is nothing to recover (no failed candidate, a recovery already active or already claimed,
    the branch moved, a pull request exists). A :class:`PreflightFailureClass` means a failed candidate exists but
    is not automatically recoverable (non-test gate, ambiguous evidence, exhausted budget): it stays terminal and
    the caller reports it once. Every condition is re-checked by ``authorize`` and by the ledger fold.
    """

    if view.active is not None or not view.claimed:
        return None
    parent = view.authorizations[view.claimed[-1]]
    failure = parent.evidence.get(state.FAILED)
    interrupted = (
        state.recovery_unstarted_on_ledger(parent)
        and parent.evidence[state.AUTHORIZED].get("preflight_recovery") is not None
    )
    if (
        parent.state != state.FAILED
        or failure is None
        or not (
            interrupted
            or (
                failure.get("code") == state.PREFLIGHT_RECOVERY_TRIGGER
                and failure.get("failed_from_state") == state.PUBLISHED
            )
        )
        or parent.evidence[state.AUTHORIZED].get("remediation") is not None
    ):
        return None
    branch = str(parent.binding("execution_branch"))
    head = str(
        parent.evidence[state.AUTHORIZED]["preflight_recovery"]["bound_head_sha"]
        if interrupted
        else (parent.evidence.get(state.PUBLISHED) or {}).get("head_sha") or ""
    )
    if interrupted and parent.binding("base_sha") != head:
        return None
    done = state.preflight_recoveries(view, branch)
    attempt = len(done) + 1
    # Issue #716: only a recovery whose ledger AND authorizing run both prove it never reached execution is spared
    # the execution budget; anything less counts as executed. An unreadable run is FactsUnavailable, never a guess.
    proven = {
        item.authorization_id
        for item in done
        if state.recovery_unstarted_on_ledger(item) and execution_never_scheduled(github, configuration, item)
    }
    if interrupted and parent.authorization_id not in proven:
        return PreflightFailureClass("unknown", reason="execution of the interrupted recovery cannot be ruled out")
    if state.preflight_recovery_budget_refusal(done, unstarted=lambda item: item.authorization_id in proven):
        return PreflightFailureClass("unknown", reason="RECOVERY_BUDGET_EXHAUSTED")
    ref = definitive(github.get(f"/repos/{configuration.repository}/git/ref/heads/{branch}"))
    current = (ref.get("object") or {}).get("sha") if isinstance(ref, Mapping) else None
    if current != head or _SHA40.fullmatch(head) is None:
        return None  # the branch moved or vanished: the failure no longer describes the candidate
    if _pull_requests(github, configuration, branch):
        return None  # a pull request exists: that is the finding-remediation path, never this one
    conclusion, run_id = _preflight(github, configuration, head)
    if conclusion != "failure" or run_id is None:
        return PreflightFailureClass("unknown", reason="the authoritative preflight is not a definitive failure")
    jobs = definitive(github.get(f"/repos/{configuration.repository}/actions/runs/{run_id}/attempts/1/jobs"))
    listing = jobs.get("jobs") if isinstance(jobs, Mapping) else None
    if not isinstance(listing, list):
        raise FactsUnavailable("preflight jobs missing")
    named = [job for job in listing if isinstance(job, Mapping) and job.get("name") == PREFLIGHT_JOB_NAME]
    if len(named) != 1 or named[0].get("conclusion") != "failure" or type(named[0].get("id")) is not int:
        return PreflightFailureClass("unknown", reason="the authoritative preflight job is not one failed job")
    job = named[0]
    failed_steps = [
        str(step.get("name"))
        for step in job.get("steps") or []
        if isinstance(step, Mapping) and step.get("conclusion") == "failure"
    ]
    if failed_steps != [PREFLIGHT_RECOVERABLE_STEP]:
        return PreflightFailureClass("unknown", reason="the failed preflight step is not the shared Pytest lane")
    text = definitive(job_log(int(job["id"])))
    if not isinstance(text, str):
        raise FactsUnavailable("preflight job log missing")
    classified = classify_preflight_log(text)
    if classified.kind != "deterministic_test_failure":
        return classified
    return PreflightRecoveryCandidate(
        branch=branch,
        bound_head_sha=head,
        parent_authorization_id=parent.authorization_id,
        attempt=attempt,
        run_id=run_id,
        run_attempt=1,
        job_id=int(job["id"]),
        failed_tests=classified.failed_tests,
    )


def _prepublication_recovery_facts(
    github: GitHub,
    configuration: Configuration,
    view: state.LedgerView,
    issue: int,
    parent: state.AuthorizationView,
) -> tuple[str, str, int] | PreflightFailureClass | None:
    """Shared fail-closed live admission for signed pre-publication recovery.

    Validator and executor-timeout recovery must not drift in budget, branch,
    base, Issue claims, or unknown-fact handling.
    """
    bound = parent.evidence[state.AUTHORIZED]
    if bound.get("remediation") is not None or bound.get("preflight_recovery") is not None:
        return PreflightFailureClass("unknown", reason="a published lineage is never repaired before publication")
    branch, base = str(parent.binding("execution_branch")), str(parent.binding("base_sha"))
    done = state.preflight_recoveries(view, branch)
    proven = {
        item.authorization_id
        for item in done
        if state.recovery_unstarted_on_ledger(item) and execution_never_scheduled(github, configuration, item)
    }
    if state.recovery_unstarted_on_ledger(parent) and parent.authorization_id not in proven:
        return PreflightFailureClass("unknown", reason="execution of the interrupted recovery cannot be ruled out")
    if state.preflight_recovery_budget_refusal(done, unstarted=lambda item: item.authorization_id in proven):
        return PreflightFailureClass("unknown", reason="RECOVERY_BUDGET_EXHAUSTED")
    repository = configuration.repository
    if definitive(github.get(f"/repos/{repository}/git/ref/heads/{branch}")) is not None:
        return PreflightFailureClass("unknown", reason="the never-published branch exists")
    if _pull_requests(github, configuration, branch):
        return None
    compare = definitive(github.get(f"/repos/{repository}/compare/{base}...main"))
    if not isinstance(compare, Mapping) or compare.get("status") not in {"ahead", "identical"}:
        return PreflightFailureClass("unknown", reason="the bound base is no longer on main")
    live = definitive(github.get(f"/repos/{repository}/issues/{issue}"))
    if not isinstance(live, Mapping):
        raise FactsUnavailable("the governing Issue is not observable")
    claims = bound["claims"]
    if (
        state.sha256_hex(str(live.get("title") or "").encode("utf-8")) != claims["title_sha256"]
        or state.sha256_hex(str(live.get("body") or "").encode("utf-8")) != claims["body_sha256"]
    ):
        return PreflightFailureClass("unknown", reason="the Issue changed after the failed authorization")
    return branch, base, len(done) + 1


@dataclass(frozen=True, slots=True)
class ValidatorRecoveryCandidate:
    """One signed, repairable pre-publication Ruff failure (ADR 0039 L10). Every field is a ledger fact."""

    branch: str
    bound_base_sha: str
    parent_authorization_id: str
    attempt: int
    failure: Mapping[str, Any]


def eligible_validator_recovery(
    github: GitHub, configuration: Configuration, view: state.LedgerView, issue: int
) -> ValidatorRecoveryCandidate | PreflightFailureClass | None:
    """ADR 0039 L10: the one repairable Ruff failure of this Issue, why it stays terminal, or ``None``.

    Only the signed ledger names the failure: no log, comment or receipt is read here. The live facts can only
    narrow it. A branch that now exists, a pull request, a base no longer on main, or an edited Issue is stale, and
    every indefinite read stops the pass. ``authorize`` and the ledger fold re-apply the binding rules under CAS.
    """

    if view.active is not None or not view.claimed:
        return None
    parent = view.authorizations[view.claimed[-1]]
    source = state.validator_failure_source(parent)
    if source is None:
        return None
    admitted = _prepublication_recovery_facts(github, configuration, view, issue, parent)
    if not isinstance(admitted, tuple):
        return admitted
    branch, base, attempt = admitted
    return ValidatorRecoveryCandidate(
        branch=branch,
        bound_base_sha=base,
        parent_authorization_id=parent.authorization_id,
        attempt=attempt,
        failure=dict(source),
    )


@dataclass(frozen=True, slots=True)
class TimeoutRecoveryCandidate:
    """One signed, recoverable pre-publication executor timeout (Issue #705). Every field is a ledger fact."""

    branch: str
    bound_base_sha: str
    parent_authorization_id: str
    attempt: int
    failed_run_id: int


def eligible_timeout_recovery(
    github: GitHub, configuration: Configuration, view: state.LedgerView, issue: int
) -> TimeoutRecoveryCandidate | PreflightFailureClass | None:
    """Issue #705: the one recoverable executor timeout of this Issue, why it stays terminal, or ``None``.

    Only the signed ledger names the failure: the exact signed run that recorded ``EXECUTOR_RESULT_TIMEOUT``
    from ``AUTHORIZED``. Nothing was published, so this is never an L9 preflight recovery: the branch must not
    exist, no pull request may be open, the bound base must still be on main and the Issue unchanged. Every
    indefinite read stops the pass; ``authorize`` and the ledger fold re-apply the binding rules under CAS.
    """

    if view.active is not None or not view.claimed:
        return None
    parent = view.authorizations[view.claimed[-1]]
    source = state.timeout_failure_source(parent)
    if source is None:
        return None
    admitted = _prepublication_recovery_facts(github, configuration, view, issue, parent)
    if not isinstance(admitted, tuple):
        return admitted
    branch, base, attempt = admitted
    return TimeoutRecoveryCandidate(
        branch=branch,
        bound_base_sha=base,
        parent_authorization_id=parent.authorization_id,
        attempt=attempt,
        failed_run_id=int(source["failed_run_id"]),
    )


#: ADR 0039 L7 (RD-6): the one GraphQL mutation a control job may perform. It resolves exactly one thread, and
#: the repository has no other review-mutation path, so a review can never be edited, dismissed or approved here.
RESOLVE_THREAD_MUTATION: Final = """
mutation ResolveHunterThread($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) { thread { id isResolved } }
}
"""

#: ADR 0039 L7: the review threads of one pull request at its current head. The first comment's database id is
#: the authenticated reviewer thread the finding was minted from, so nothing here trusts a stored node id.
REVIEW_THREADS_QUERY: Final = """
query HunterReviewThreads($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefOid
      reviewThreads(first: 100) {
        nodes {
          id
          isResolved
          isOutdated
          comments(first: 1) { nodes { databaseId path body originalCommit { oid } } }
        }
      }
    }
  }
}
"""

#: ADR 0039 L7 (RD-6): the one pull-request reply a control job may post, on the exact finding's thread.
THREAD_REPLY_PATH: Final = "/repos/{repository}/pulls/{number}/comments/{comment_id}/replies"


@dataclass(frozen=True, slots=True)
class ReviewThread:
    """One authenticated reviewer thread at the pull request's current head."""

    node_id: str
    resolved: bool
    outdated: bool
    comment_id: int
    path: str
    fingerprint: str | None
    original_commit: str | None = None


def review_threads(github: GitHub, configuration: Configuration, number: int) -> tuple[str, tuple[ReviewThread, ...]]:
    """``(head_sha, threads)`` for one pull request, read at its exact current head. Malformed is indefinite.

    The head comes from the same query that reads the threads, so a thread can never be compared against a
    head observed a moment later: both facts describe the same immutable commit.
    """

    owner, _, name = configuration.repository.partition("/")
    payload = definitive(github.graphql(REVIEW_THREADS_QUERY, {"owner": owner, "name": name, "number": number}))
    repository = payload.get("repository") if isinstance(payload, Mapping) else None
    pull = repository.get("pullRequest") if isinstance(repository, Mapping) else None
    head = str((pull or {}).get("headRefOid") or "")
    if not isinstance(pull, Mapping) or _SHA40.fullmatch(head) is None:
        raise FactsUnavailable("the pull request's review threads are not observable at its head")
    threads: list[ReviewThread] = []
    for node in (pull.get("reviewThreads") or {}).get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        first = ((node.get("comments") or {}).get("nodes") or [{}])[0]
        identity, comment, path = node.get("id"), first.get("databaseId"), str(first.get("path") or "")
        if not isinstance(identity, str) or type(comment) is not int:
            continue
        try:
            fingerprint = knowledge.fingerprint(path, knowledge.normalized_claim(str(first.get("body") or "")))
        except knowledge.FindingRefused:
            fingerprint = None  # a thread with no textual claim carries no finding to compare
        original = first.get("originalCommit")
        original_commit = original.get("oid") if isinstance(original, Mapping) else None
        threads.append(
            ReviewThread(
                identity,
                node.get("isResolved") is True,
                node.get("isOutdated") is True,
                comment,
                path,
                fingerprint,
                original_commit if isinstance(original_commit, str) and _SHA40.fullmatch(original_commit) else None,
            )
        )
    return head, tuple(threads)


@dataclass(frozen=True, slots=True)
class ResolutionProof:
    """Everything ADR 0039 L7 requires before one exact review thread may be answered and resolved.

    There are exactly two evidence modes, both bound to the same live exact head: a governed Issue
    Agent remediation (``adoption_receipt_sha256 is None``, with a real ``authorization_id``) and a
    manually created PR adopted from a signed Knowledge Receipt plus the owner's authenticated
    disposition reply (``authorization_id == ""``, ``adoption_receipt_sha256`` set). A manual PR never
    manufactures an execution ledger, authorization or PUBLISHED record.
    """

    finding_id: str
    pull_request_number: int
    thread: ReviewThread
    remediated_head_sha: str
    preflight_run_id: int
    authorization_id: str
    receipt_sha256: str
    regression_tests: tuple[str, ...]
    family_id: str | None
    adoption_receipt_sha256: str | None = None
    existing_reply_id: int | None = None
    original_review_head: str | None = None
    owner_adjudication: Mapping[str, Any] | None = None


def _current_thread_conflict(
    threads: Sequence[ReviewThread],
    comment_id: int,
    fingerprint: str | None,
    *,
    original_review_head: str | None = None,
) -> bool:
    """One shared decision: is this claim still open in a current thread?

    Both proof construction and the later mutation must make the same check on
    their own read. Reusing this decision prevents a proof minted against an
    earlier snapshot from authorizing a resolve after an equivalent thread was
    added or reopened; an outdated or already-resolved thread carries no
    recurrence.
    """

    return any(
        not thread.outdated
        and not thread.resolved
        and not (
            thread.comment_id == comment_id
            and original_review_head is not None
            and thread.original_commit == original_review_head
        )
        and (thread.comment_id == comment_id or (fingerprint is not None and thread.fingerprint == fingerprint))
        for thread in threads
    )


def exact_head_proof(
    github: GitHub,
    configuration: Configuration,
    known: knowledge.KnowledgeView,
    ledger: state.LedgerView,
    finding_id: str,
) -> ResolutionProof | None:
    """ADR 0039 L7 (RD-6): the proof that *this* head closed *this* finding, or ``None``.

    Every condition is a definitive fact or a verified ledger fact, and any one of them failing yields ``None``:

    1. the finding is proven-classified and still open in the verified knowledge ledger;
    2. the pull request's own current head is the head that exactly one remediation authorization of this Issue
       published for this finding -- so the proof cannot be about an outdated head;
    3. the hosted Pre-PR Preflight succeeded at exactly that head;
    4. the review cycle at exactly that head leaves no unresolved, current thread carrying this finding's
       comment id or fingerprint -- so neither an outdated thread nor one someone else resolved is proof.

    A brand-new family candidate has no family yet, so condition 1 fails and the thread is never resolved: the
    finding stays known and unresolved until the registry promotion lands and a later cycle proves it.
    """

    item = known.findings.get(finding_id)
    if item is None or not item.open or item.classifications.get("proven") is None:
        return None
    head, threads = review_threads(github, configuration, item.pull_request_number)
    comment_id = int(item.ingested["provenance"]["comment_id"])
    if _current_thread_conflict(threads, comment_id, str(item.ingested["fingerprint"])):
        return None  # the same claim is still open at this head: nothing resolves and readiness stays blocked
    published = [
        authorization
        for authorization in ledger.authorizations.values()
        if authorization.state == state.PUBLISHED
        and authorization.evidence.get(state.PUBLISHED, {}).get("head_sha") == head
        and (authorization.evidence.get(state.AUTHORIZED) or {}).get("remediation") is not None
        and finding_id in authorization.evidence[state.AUTHORIZED]["remediation"]["finding_ids"]
    ]
    if len(published) != 1:
        return None  # zero or ambiguous: never resolve against an authorization we cannot name uniquely
    conclusion, preflight_run = _preflight(github, configuration, head)
    if conclusion != "success" or preflight_run is None:
        return None  # an outstanding or failed exact-head gate is not proof
    # The thread this job answers and resolves is the finding's own authenticated thread, which after the fix
    # is typically outdated because it was written against the previous head. Recurrence is judged only on the
    # *current* threads above; the resolution acts on the original thread.
    matched = [thread for thread in threads if thread.comment_id == comment_id]
    if len(matched) != 1:
        return None  # the exact authenticated thread is not observable: nothing is resolved by guesswork
    thread = matched[0]
    validation = published[0].evidence[state.VALIDATED]
    return ResolutionProof(
        finding_id,
        item.pull_request_number,
        thread,
        head,
        preflight_run,
        published[0].authorization_id,
        str(validation["receipt_sha256"]),
        tuple(sorted(item.classifications["proven"]["regression_tests"])),
        remediation.proven_family(known, finding_id),
    )


def live_evidence_reply(
    github: GitHub,
    configuration: Configuration,
    number: int,
    thread: ReviewThread,
    exact_head: str,
    *,
    family_id: str,
    tests: Sequence[str],
) -> int | None:
    """The id of an already-posted, authoritative owner evidence reply on this exact thread, or ``None``.

    This is the idempotency read: a signed receipt is minted from an owner's structured disposition, so a
    retry, a lost acknowledgement or a resolve that landed before its ledger record must reuse that reply
    rather than post a second one. The author, the finding's thread, the confirmation, the exact head, the
    family and every regression selector must all match; anything else is not evidence and is ignored.

    A short, observed page proves the end of the list. An unavailable page or a full page
    at the pagination limit leaves the presence of a matching reply unknown.
    """

    wanted = {str(item).upper() for item in tests}
    base_path = f"/repos/{configuration.repository}/pulls/{number}/comments"

    for page in range(1, 101):
        path = f"{base_path}?per_page={COMMENTS_PAGE_SIZE}&page={page}"
        comments = definitive(github.get(path))
        if not isinstance(comments, list):
            raise FactsUnavailable("review comments are not observable")

        for item in comments:
            if not isinstance(item, Mapping) or item.get("in_reply_to_id") != thread.comment_id:
                continue
            user = item.get("user")
            if not isinstance(user, Mapping) or str(user.get("login") or "") != configuration.owner_login:
                continue
            body = str(item.get("body") or "")
            classification, _substance, fix_reference = split_owner_disposition(body)
            if classification != "confirmed" or fix_reference != exact_head:
                continue
            family = _OWNER_FAMILY_TAG.search(body)
            if family is None or family.group(1).upper() != family_id.upper():
                continue
            if {selector.upper() for selector in owner_test_selectors(body)} != wanted:
                continue
            identity = item.get("id")
            if type(identity) is int and identity > 0:
                return identity

        if len(comments) < COMMENTS_PAGE_SIZE:
            return None

    raise FactsUnavailable("review comment pagination limit reached before the end of the list")


def _live_scoped_owner_adjudication(
    github: GitHub,
    configuration: Configuration,
    number: int,
    thread: ReviewThread,
    source: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Re-observe the signed v2 source, not a similar owner reply.

    The PR and exact comment REST resources establish repository, owner, open
    state and revision; the bounded thread-comment inventory excludes another
    structured disposition. An ambiguous observation grants no mutation.
    """
    try:
        proof = validate_owner_adjudication(
            dict(source), repository=configuration.repository, owner_login=configuration.owner_login
        )
        if (
            proof["source_pr"] != number
            or proof["opening_comment_id"] != thread.comment_id
            or proof["affected_path"] != thread.path
        ):
            return None
        root = f"/repos/{configuration.repository}/pulls"
        pr = definitive(github.get(f"{root}/{number}"))
        if not isinstance(pr, Mapping):
            return None
        base, head = pr.get("base"), pr.get("head")
        repo = base.get("repo") if isinstance(base, Mapping) else None
        owner = repo.get("owner") if isinstance(repo, Mapping) else None
        if (
            pr.get("number") != number
            or pr.get("state") != "open"
            or pr.get("merged") is not False
            or not isinstance(head, Mapping)
            or head.get("sha") != proof["reviewed_head_sha"]
            or not isinstance(base, Mapping)
            or base.get("sha") != proof["reviewed_base_sha"]
            or not isinstance(repo, Mapping)
            or repo.get("id") != configuration.repository_id
            or repo.get("full_name") != configuration.repository
            or not isinstance(owner, Mapping)
            or owner.get("id") != proof["owner_id"]
            or owner.get("login") != configuration.owner_login
        ):
            return None

        def exact_reply(item: Any) -> bool:
            if not isinstance(item, Mapping):
                return False
            author = item.get("user")
            return bool(
                item.get("id") == proof["reply_comment_id"]
                and item.get("in_reply_to_id") == thread.comment_id
                and item.get("pull_request_url") == f"https://api.github.com{root}/{number}"
                and item.get("path") == thread.path
                and isinstance(author, Mapping)
                and author.get("id") == proof["owner_id"]
                and author.get("login") == configuration.owner_login
                and item.get("body") == proof["reply_body"]
            )

        direct = definitive(github.get(f"{root}/comments/{proof['reply_comment_id']}"))
        if not exact_reply(direct):
            return None
        seen = 0
        for page in range(1, 101):
            comments = definitive(github.get(f"{root}/{number}/comments?per_page={COMMENTS_PAGE_SIZE}&page={page}"))
            if not isinstance(comments, list):
                return None
            for item in comments:
                if not isinstance(item, Mapping):
                    return None
                if item.get("id") == proof["reply_comment_id"]:
                    if not exact_reply(item):
                        return None
                    seen += 1
                    continue
                if item.get("in_reply_to_id") != thread.comment_id:
                    continue
                author = item.get("user")
                if not isinstance(author, Mapping):
                    return None
                if author.get("id") == proof["owner_id"] or author.get("login") == configuration.owner_login:
                    body = item.get("body")
                    if (
                        author.get("id") != proof["owner_id"]
                        or author.get("login") != configuration.owner_login
                        or not isinstance(body, str)
                        or split_owner_disposition(body)[0] is not None
                        or _OWNER_FAMILY_TAG.search(body) is not None
                        or owner_test_selectors(body)
                    ):
                        return None
            if len(comments) < COMMENTS_PAGE_SIZE:
                return proof if seen == 1 else None
        return None
    except (FactsUnavailable, KnowledgeExtractionError):
        return None


def manual_adoption_proof(
    github: GitHub,
    configuration: Configuration,
    known: knowledge.KnowledgeView,
    finding_id: str,
) -> ResolutionProof | None:
    """ADR 0039 L7 manual-PR adoption: adopt exact-head evidence, never invent an execution ledger.

    A manually created PR has no Issue Agent authorization and no ``PUBLISHED`` record. Its admissible
    evidence is exactly what the repository itself produced and signed: a ``knowledge_receipt`` bound to
    the live exact head with a canonical family and regression selectors, the owner's authenticated
    disposition reply carrying the same facts, and a successful hosted exact-head Pre-PR Preflight. The
    live review-cycle read also binds the proof to one observable, unresolved finding thread with no
    current repeat of the claim. Missing, stale, ambiguous or unauthenticated facts yield ``None``.
    """

    item = known.findings.get(finding_id)
    if item is None or not item.open or item.proven is not None:
        return None
    receipt = item.receipt
    if receipt is None or receipt.get("outcome") != "matched-family" or not receipt.get("family_id"):
        return None
    head = str(receipt.get("correction_commit") or "")
    if _SHA40.fullmatch(head) is None:
        return None
    scoped = receipt.get("adjudication")
    owner_adjudication = None
    # Retain the legacy cheap refusal before any authenticated API read.
    if scoped is None and knowledge.verified_manual_adoption_at_head(known, finding_id, exact_head=head) is None:
        return None
    live_head, threads = review_threads(github, configuration, item.pull_request_number)
    if live_head != head:
        return None
    comment_id = int(item.ingested["provenance"]["comment_id"])
    reviewed_head = str(item.ingested["provenance"]["reviewed_head_sha"])
    original_review_head = reviewed_head if reviewed_head != head else None
    if _current_thread_conflict(
        threads, comment_id, str(item.ingested["fingerprint"]), original_review_head=original_review_head
    ):
        return None  # the claim is still open at this head: no adoption, readiness stays blocked
    matched = [thread for thread in threads if thread.comment_id == comment_id]
    if len(matched) != 1:
        return None
    tests = tuple(sorted({str(item) for item in receipt.get("regression_evidence") or []}))
    if not tests:
        return None
    if scoped is not None:
        if not isinstance(scoped, Mapping) or not isinstance(scoped.get("source"), Mapping):
            return None
        owner_adjudication = _live_scoped_owner_adjudication(
            github, configuration, item.pull_request_number, matched[0], scoped["source"]
        )
        if owner_adjudication is None:
            return None
        reply_id = owner_adjudication["reply_comment_id"]
    else:
        reply_id = live_evidence_reply(
            github,
            configuration,
            item.pull_request_number,
            matched[0],
            head,
            family_id=str(receipt["family_id"]),
            tests=tests,
        )
    if reply_id is None:
        return None
    digest = knowledge.verified_manual_adoption_at_head(
        known, finding_id, exact_head=head, owner_adjudication=owner_adjudication
    )
    if digest is None:
        return None
    conclusion, preflight_run = _preflight(github, configuration, head)
    if conclusion != "success" or preflight_run is None:
        return None
    return ResolutionProof(
        finding_id,
        item.pull_request_number,
        matched[0],
        head,
        preflight_run,
        "",  # no Issue Agent authorization exists for a manual PR; never fabricate one
        digest,
        tests,
        str(receipt["family_id"]),
        adoption_receipt_sha256=digest,
        existing_reply_id=reply_id,
        original_review_head=original_review_head,
        owner_adjudication=owner_adjudication,
    )


def resolve_thread(github: GitHub, configuration: Configuration, proof: ResolutionProof, body: str) -> int | None:
    """Post the one evidence reply (unless a valid one already exists) and resolve exactly that thread.

    Nothing else is ever written. Every mode re-reads the exact head and the review threads immediately before
    any write, then applies the same current-fingerprint decision proof construction used. A head move, a newly
    added or reopened equivalent current thread, a moved thread or an indefinite read is therefore a safe no-op,
    and an already-posted owner reply is reused instead of posting a duplicate. A reply that landed but whose
    resolve was refused is not a resolution: the next pass re-observes the thread rather than reporting success.
    """

    try:
        head, threads = review_threads(github, configuration, proof.pull_request_number)
        if head != proof.remediated_head_sha:
            return None
        original_review_head = (
            proof.original_review_head if proof.adoption_receipt_sha256 and proof.original_review_head != head else None
        )
        if _current_thread_conflict(
            threads, proof.thread.comment_id, proof.thread.fingerprint, original_review_head=original_review_head
        ):
            return None  # the claim is still open at this head: proof cannot authorize a mutation
        matched = [
            thread
            for thread in threads
            if thread.comment_id == proof.thread.comment_id and thread.node_id == proof.thread.node_id
        ]
        if len(matched) != 1:
            return None
        thread = matched[0]
        reply_id = proof.existing_reply_id
        if proof.owner_adjudication is not None:
            source = proof.owner_adjudication
            if (
                proof.adoption_receipt_sha256 is None
                or reply_id != source.get("reply_comment_id")
                or source.get("reviewed_head_sha") != head
                or thread.fingerprint != proof.thread.fingerprint
                or _live_scoped_owner_adjudication(github, configuration, proof.pull_request_number, thread, source)
                is None
            ):
                return None
        if reply_id is not None:
            if thread.resolved:
                return reply_id  # already resolved: a retry only records the same evidence, never mutates again
        else:
            # Governed proof: no second reply exists; reply on the proven thread, then resolve it.
            posted = definitive(
                github.reply(
                    THREAD_REPLY_PATH.format(
                        repository=configuration.repository,
                        number=proof.pull_request_number,
                        comment_id=proof.thread.comment_id,
                    ),
                    {"body": body, "in_reply_to": proof.thread.comment_id},
                )
            )
            if not isinstance(posted, Mapping) or type(posted.get("id")) is not int:
                return None
            reply_id = int(posted["id"])
        resolved = definitive(github.graphql(RESOLVE_THREAD_MUTATION, {"threadId": thread.node_id}))
    except FactsUnavailable:
        # An indefinite read or write is never reported as a resolution: the finding stays open and the next
        # pass re-observes the thread, so an ambiguous or lost acknowledgement cannot look like success.
        return None
    if proof.owner_adjudication is not None:
        # Do not perform post-write reads when the mutation was refused.
        event = resolved.get("resolveReviewThread") if isinstance(resolved, Mapping) else None
        scoped_result = event.get("thread") if isinstance(event, Mapping) else None
        if not isinstance(scoped_result, Mapping) or scoped_result.get("isResolved") is not True:
            return None
        # GitHub has no compare-and-swap on raw reply bytes. A successful
        # transport response alone is not durable proof if facts changed
        # during the mutation; recover through a fresh exact observation.
        try:
            after_head, after_threads = review_threads(github, configuration, proof.pull_request_number)
            after = [
                item
                for item in after_threads
                if item.node_id == thread.node_id
                and item.comment_id == thread.comment_id
                and item.fingerprint == thread.fingerprint
            ]
            if (
                after_head != proof.remediated_head_sha
                or len(after) != 1
                or not after[0].resolved
                or _current_thread_conflict(
                    after_threads, thread.comment_id, thread.fingerprint, original_review_head=original_review_head
                )
                or _live_scoped_owner_adjudication(
                    github, configuration, proof.pull_request_number, after[0], proof.owner_adjudication
                )
                is None
            ):
                return None
        except FactsUnavailable:
            return None
    result = resolved.get("resolveReviewThread", {}).get("thread") if isinstance(resolved, Mapping) else None
    return reply_id if isinstance(result, Mapping) and result.get("isResolved") is True else None


def _preflight(github: GitHub, configuration: Configuration, head_sha: str) -> tuple[str | None, int | None]:
    query = urllib.parse.urlencode({"head_sha": head_sha, "event": "push", "per_page": 100})
    path = f"/repos/{configuration.repository}/actions/workflows/{PREFLIGHT_WORKFLOW_FILE}/runs?{query}"
    listing = definitive(github.get(path))
    if not isinstance(listing, Mapping) or not isinstance(listing.get("workflow_runs"), list):
        raise FactsUnavailable("preflight listing missing")
    runs = [
        run
        for run in listing["workflow_runs"]
        if (
            isinstance(run, Mapping)
            and run.get("head_sha") == head_sha
            and run.get("event") == "push"
            and run.get("head_branch") is not None
            and run.get("run_attempt") == 1
            and (run.get("repository") or {}).get("id") == configuration.repository_id
            and (run.get("head_repository") or {}).get("id") == configuration.repository_id
        )
    ]
    if not runs:
        return None, None
    latest = max(runs, key=lambda run: (int(run.get("run_number", 0)), int(run.get("id", 0))))
    if latest.get("status") != "completed":
        return None, None
    return str(latest.get("conclusion")), int(latest["id"])


def _resume_run_status(github: GitHub, configuration: Configuration, view: state.AuthorizationView) -> str | None:
    pending = view.pending_resume
    assert pending is not None
    if pending["bound_run_id"] is not None:
        run = definitive(github.get(f"/repos/{configuration.repository}/actions/runs/{pending['bound_run_id']}"))
        if not isinstance(run, Mapping):
            return "concluded"  # the bound run was deleted: it can never produce the stage output
        if run.get("status") not in _ACTIVE_RUN_STATUSES:
            return "concluded"
        # The run is still in flight only because a later job (finalize, this observer) is running. The stage output
        # is written by the stage job alone, so once that job has completed the output either exists or never will:
        # waiting for the whole run, or for the next scheduled observer, would only add idle time.
        job, _completed = _job(github, configuration.repository, int(pending["bound_run_id"]), STAGE_JOBS[view.state])
        return "concluded" if job is not None and job.get("status") == "completed" else "active"
    query = urllib.parse.urlencode({"event": "workflow_dispatch", "branch": "main", "per_page": 100})
    workflow = Path(LIFECYCLE_WORKFLOW).name
    listing = definitive(github.get(f"/repos/{configuration.repository}/actions/workflows/{workflow}/runs?{query}"))
    if not isinstance(listing, Mapping) or not isinstance(listing.get("workflow_runs"), list):
        raise FactsUnavailable("resume run listing missing")
    carrying = [run for run in listing["workflow_runs"] if pending["nonce"] in str(run.get("display_title", ""))]
    if not carrying:
        return None
    return "active" if any(run.get("status") in _ACTIVE_RUN_STATUSES for run in carrying) else "concluded"


def observe(
    github: GitHub,
    configuration: Configuration,
    view: state.AuthorizationView,
    *,
    now: str,
    executor_advisory_code: str | None = None,
    executor_stderr_category: str | None = None,
    executor_probe_category: str | None = None,
    executor_canary_refusal: Mapping[str, Any] | None = None,
) -> Observation:
    """Definitive GitHub facts for one active authorization. Any indefinite read raises ``FactsUnavailable``."""

    repository = configuration.repository
    branch = view.binding("execution_branch")
    current = view.state
    ref = definitive(github.get(f"/repos/{repository}/git/ref/heads/{branch}"))
    remote_head = None
    if isinstance(ref, Mapping):
        remote_head = (ref.get("object") or {}).get("sha")
        if not isinstance(remote_head, str) or _SHA40.fullmatch(remote_head) is None:
            raise FactsUnavailable("malformed ref")
    pulls = _pull_requests(github, configuration, branch)
    stage_active = False
    executor_job_id: int | None = None
    executor_conclusion: str | None = None
    job_name = STAGE_JOBS.get(current)
    if job_name is not None:
        job, run_completed = _job(github, repository, _owning_run(view), job_name)
        if job is None:
            stage_active = not run_completed
        else:
            stage_active = job.get("status") != "completed"
            if current in (state.AUTHORIZED, state.FALLBACK_AUTHORIZED):
                executor_job_id = int(job["id"])
                executor_conclusion = str(job.get("conclusion"))
    fields: dict[str, Any] = {
        "stage_run_active": stage_active,
        "remote_branch_head": remote_head,
        "open_draft_pr": pulls[0] if pulls else None,
        "now": now,
    }
    observation: dict[str, Any] = {}
    if current == state.AUTHORIZED:
        name = state.result_artifact_name(view.authorization_id)
        fields["result_artifacts"] = _named_artifacts(github, repository, int(view.binding("authorize_run_id")), name)
        fields["executor_conclusion"] = executor_conclusion
        if executor_advisory_code in state.ADVISORY_CODES:
            fields["executor_advisory_code"] = executor_advisory_code
        # Untrusted job outputs, admitted only from their closed vocabulary (ADR 0041 F2).
        if executor_stderr_category in state.FALLBACK_SIGNAL_CATEGORIES:
            fields["executor_stderr_category"] = executor_stderr_category
        if executor_probe_category in state.FALLBACK_SIGNAL_CATEGORIES:
            fields["executor_probe_category"] = executor_probe_category
        # ADR 0041 F8: admitted only in its closed ledger form; it can only complete an armed, signed canary.
        if state.canary_refusal_conforms(executor_canary_refusal):
            fields["executor_canary_refusal"] = dict(executor_canary_refusal or {})
        observation["executor_job_id"] = executor_job_id
    if current == state.FALLBACK_AUTHORIZED:
        run_id = _owning_run(view)  # the owner-approved resume run, once one has claimed its nonce
        fields["result_artifacts"] = _named_artifacts(
            github, repository, run_id, state.result_artifact_name(view.authorization_id)
        ) + _named_artifacts(github, repository, run_id, state.fallback_result_artifact_name(view.authorization_id))
        if view.staged_execution:
            fields["checkpoint_artifacts"] = _named_artifacts(
                github,
                repository,
                run_id,
                state.stage_checkpoint_artifact_name(view.authorization_id, len(view.stage_checkpoints) + 1),
            )
        fields["executor_conclusion"] = executor_conclusion
        if executor_advisory_code in state.ADVISORY_CODES:
            fields["executor_advisory_code"] = executor_advisory_code
        observation["executor_job_id"] = executor_job_id
        if view.pending_resume is not None:
            fields["resume_run_status"] = _resume_run_status(github, configuration, view)
    if current in (state.RESULT_BOUND, state.VALIDATED):
        bound_id = view.evidence[state.RESULT_BOUND]["result_artifact"]["artifact_id"]
        item = definitive(github.get(f"/repos/{repository}/actions/artifacts/{bound_id}"))
        fields["result_artifacts"] = (_artifact_fact(item),) if isinstance(item, Mapping) else ()
        if view.pending_resume is not None:
            fields["resume_run_status"] = _resume_run_status(github, configuration, view)
    if current == state.RESULT_BOUND:
        receipt, run_id = _stage_outcome(github, configuration, view, "validation")
        fields["receipt"] = receipt if receipt is not None and _receipt_matches(view, receipt) else None
        observation["receipt_run_id"] = run_id if fields["receipt"] is not None else None
    if current == state.VALIDATED:
        if lineage_branch_unpublished(view.evidence[state.AUTHORIZED], remote_head):
            remote_head = None
            fields["remote_branch_head"] = None
        if remote_head is not None:
            commit = definitive(github.get(f"/repos/{repository}/commits/{remote_head}"))
            fields["remote_head_conforms"] = isinstance(commit, Mapping) and remote_head_conforms(
                commit, view, configuration
            )
        outcome, _ = _stage_outcome(github, configuration, view, "publication")
        if (
            outcome is not None
            and set(outcome) == {"schema_version", "authorization_id", "verdict", "code"}
            and outcome.get("schema_version") == OUTCOME_SCHEMA_VERSION
            and outcome.get("authorization_id") == view.authorization_id
            and outcome.get("verdict") == "REFUSED"
            and outcome.get("code") in state.PUBLICATION_REFUSAL_CODES
        ):
            fields["publication_refusal_code"] = outcome["code"]
    if current == state.PUBLISHED:
        head = view.evidence[state.PUBLISHED]["head_sha"]
        conforming = [
            pr
            for pr in pulls
            if pr.get("draft") is True
            and (pr.get("base") or {}).get("ref") == "main"
            and (pr.get("head") or {}).get("sha") == head
            and (pr.get("head") or {}).get("repo", {}).get("id") == configuration.repository_id
            and (pr.get("base") or {}).get("repo", {}).get("id") == configuration.repository_id
        ]
        fields["open_draft_pr"] = conforming[0] if len(conforming) == 1 else None
        conclusion, preflight_run = _preflight(github, configuration, head)
        fields["preflight_conclusion"] = conclusion
        observation["pull_request"] = fields["open_draft_pr"]
        observation["preflight_run_id"] = preflight_run
    return Observation(state.Facts(**fields), **observation)


# --- recording ------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Writer:
    """The control job writing a record (bound to its own run; checked again by every later reader)."""

    workflow_path: str
    job: str
    role: str
    run_id: int
    run_attempt: int
    head_sha: str

    def recorded_by(self) -> dict[str, Any]:
        return {
            "workflow_path": self.workflow_path,
            "job": self.job,
            "role": self.role,
            "run_id": self.run_id,
            "run_attempt": self.run_attempt,
            "head_sha": self.head_sha,
        }


def _timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(slots=True)
class Ledger:
    store: state.GitLedgerStore
    configuration: Configuration
    provenance: state.ProvenanceCheck
    signing_key: Ed25519PrivateKey
    writer: Writer
    issue: int

    def append(self, authorization_id: str, *, kind: str, target: str, evidence: Mapping[str, Any], now: str) -> str:
        """Sign and CAS-append one record on top of a freshly verified chain."""

        head, view = load_ledger(self.store, self.configuration, self.provenance, self.issue)
        record = state.sign_record(
            {
                "schema_version": state.RECORD_SCHEMA_VERSION,
                "kind": kind,
                "record_seq": view.next_seq,
                "prev_record_sha256": view.head_record_digest,
                "recorded_at": now,
                "recorded_by": self.writer.recorded_by(),
                "repository_id": self.configuration.repository_id,
                "issue_number": self.issue,
                "authorization_id": authorization_id,
                "state": target,
                "evidence": dict(evidence),
            },
            self.signing_key,
        )
        state.apply_record(view, record, trust=self.configuration.trust, provenance=self.provenance)
        try:
            return self.store.append(self.issue, head, record, view.index())
        except state.LedgerConflictError:
            raise FactsUnavailable("another writer advanced the ledger; the next step re-decides") from None


def _bound_result(
    github: GitHub, configuration: Configuration, view: state.AuthorizationView, artifact: state.ArtifactFact
) -> tuple[dict[str, Any] | None, str | None]:
    """T2 evidence from the sealed header, or the terminal code when the artifact is not the expected one."""

    ciphertext = definitive(github.download_artifact(artifact.artifact_id))
    if not isinstance(ciphertext, bytes) or artifact.size > MAX_ARTIFACT_BYTES or not artifact.digest:
        return None, "TRANSPORT_INTEGRITY_FAILED"
    bound = view.evidence[state.AUTHORIZED]
    try:
        declared = header(ciphertext)
        expected = TransportBinding(
            payload_kind="result",
            repository_id=configuration.repository_id,
            issue_number=view.records[0]["issue_number"],
            authorization_id=view.authorization_id,
            base_sha=bound["base_sha"],
            task_scope_sha256=bound["task_scope_sha256"],
            execution_id=view.execution_id,
            handoff_sha256=bound["lineage"]["handoff_sha256"],
            plaintext_sha256=declared.plaintext_sha256,
            recipient_key_id=recipient_key_id(configuration.result_recipient),
        )
    except TransportIntegrityError:
        return None, "TRANSPORT_INTEGRITY_FAILED"
    if declared != expected:
        return None, "TRANSPORT_INTEGRITY_FAILED"
    return {
        "result_artifact": {
            "run_id": _owning_run(view),
            "artifact_id": artifact.artifact_id,
            "artifact_digest": artifact.digest,
            "ciphertext_sha256": state.sha256_hex(ciphertext),
            "aad_sha256": declared.digest(),
            "recipient_key_id": declared.recipient_key_id,
        },
        "result_plaintext_sha256": declared.plaintext_sha256,
    }, None


def _bound_stage_checkpoint(
    github: GitHub,
    configuration: Configuration,
    view: state.AuthorizationView,
    artifact: state.ArtifactFact,
    executor_job_id: int,
    attestation_sha256: str | None,
) -> dict[str, Any]:
    """Bind the checkpoint of the exact completed, nonce-owned executor job.

    The isolated executor key is unchanged. The control role sees only the
    sealed header and its artifact digest, just as for final result binding.
    The next executor decrypts and verifies these exact bytes before resuming.
    """
    pending = view.pending_resume
    recipient = configuration.fallback_handoff_recipient
    if pending is None or pending["bound_run_id"] is None or recipient is None:
        raise FactsUnavailable("checkpoint has no bound execution or recipient")
    ciphertext = definitive(github.download_artifact(artifact.artifact_id))
    if not isinstance(ciphertext, bytes) or artifact.size > MAX_ARTIFACT_BYTES or not artifact.digest:
        raise Frozen("STATE_CORRUPT", "invalid stage checkpoint artifact")
    bound = view.evidence[state.AUTHORIZED]
    try:
        declared = header(ciphertext)
        index = len(view.stage_checkpoints) + 1
        expected = TransportBinding(
            payload_kind="checkpoint",
            repository_id=configuration.repository_id,
            issue_number=view.records[0]["issue_number"],
            authorization_id=view.authorization_id,
            base_sha=bound["base_sha"],
            task_scope_sha256=bound["task_scope_sha256"],
            execution_id=view.execution_id,
            handoff_sha256=bound["lineage"]["handoff_sha256"],
            plaintext_sha256=declared.plaintext_sha256,
            recipient_key_id=recipient_key_id(recipient),
            stage_index=index,
            stage_nonce=pending["nonce"],
            stage_run_id=pending["bound_run_id"],
            stage_attestation_sha256=declared.stage_attestation_sha256,
        )
        if declared != expected or (
            attestation_sha256 is not None and declared.stage_attestation_sha256 != attestation_sha256
        ):
            raise TransportIntegrityError("checkpoint identity differs")
    except TransportIntegrityError as error:
        raise Frozen("STATE_CORRUPT", "checkpoint header differs from the signed execution") from error
    return {
        "nonce": pending["nonce"],
        "stage_index": index,
        "plan_sha256": bound["lineage"]["adaptive_plan_sha256"],
        "checkpoint_artifact": {
            "run_id": pending["bound_run_id"],
            "artifact_id": artifact.artifact_id,
            "artifact_digest": artifact.digest,
            "ciphertext_sha256": state.sha256_hex(ciphertext),
            "aad_sha256": declared.digest(),
            "recipient_key_id": declared.recipient_key_id,
        },
        "checkpoint_plaintext_sha256": declared.plaintext_sha256,
        "executor_job_id": executor_job_id,
        "attestation_sha256": declared.stage_attestation_sha256,
    }


def _evidence(
    decision: state.Decision,
    view: state.AuthorizationView,
    observation: Observation,
    *,
    github: GitHub,
    configuration: Configuration,
    now: datetime,
    fallback_attestation_sha256: str | None = None,
    fallback_model: Mapping[str, Any] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """``(target_state, evidence)`` for a transition, or ``None`` when its evidence is not (yet) conforming."""

    facts, target = observation.facts, decision.target_state
    bound = view.evidence[state.AUTHORIZED]
    if target == state.FALLBACK_AUTHORIZED:
        assert decision.evidence_hint is not None
        cause = decision.evidence_hint["cause"]
        if observation.executor_job_id is None or facts.executor_conclusion not in state.EXECUTOR_CONCLUSIONS:
            return None
        admitted = {
            "primary_executor_job_id": observation.executor_job_id,
            "primary_executor_conclusion": facts.executor_conclusion,
            "primary_cause": cause,
            "stderr_category": facts.executor_stderr_category,
            "probe_category": facts.executor_probe_category,
            "primary_result_artifacts": 0,
            "fallback_executor": "codex",
            "fallback_execution_id": bound["fallback"]["execution_id"],
        }
        if cause == state.CANARY_FALLBACK_CAUSE:
            if not state.canary_refusal_conforms(facts.executor_canary_refusal):
                return None
            admitted["canary_refusal"] = dict(facts.executor_canary_refusal or {})
        return target, admitted
    if target == state.RESULT_BOUND:
        assert decision.evidence_hint is not None and not isinstance(facts.result_artifacts, type(state.UNKNOWN))
        artifact = next(a for a in facts.result_artifacts if a.artifact_id == decision.evidence_hint["artifact_id"])
        evidence, failure = _bound_result(github, configuration, view, artifact)
        if failure is not None or evidence is None or observation.executor_job_id is None:
            return state.FAILED, {"code": failure or "TRANSPORT_INTEGRITY_FAILED", "failed_from_state": view.state}
        bound_evidence = {
            **evidence,
            "executor_job_id": observation.executor_job_id,
            "executor_conclusion": facts.executor_conclusion,
            "executor_advisory_code": facts.executor_advisory_code,
        }
        if view.state == state.FALLBACK_AUTHORIZED:
            # The attestation digest is evidence only (ADR 0041 F5); a fallback result without it never binds.
            if fallback_attestation_sha256 is None or _SHA64.fullmatch(fallback_attestation_sha256) is None:
                return state.FAILED, {"code": "EXECUTOR_RESULT_REJECTED", "failed_from_state": view.state}
            bound_evidence["fallback"] = {
                "execution_attempt": 2,
                "executor": "codex",
                "attestation_sha256": fallback_attestation_sha256,
                "deadline_published_at": _timestamp(now + FALLBACK_PUBLISH_DEADLINE),
            }
            # ADR 0041 F5a: provenance only. A conforming report is recorded; anything else is left out, never guessed.
            if state.fallback_model_conforms(fallback_model):
                bound_evidence["fallback"]["model"] = dict(fallback_model or {})
        return target, bound_evidence
    if target == state.VALIDATED:
        receipt = facts.receipt
        assert isinstance(receipt, Mapping) and observation.receipt_run_id is not None
        evidence = {
            "receipt_sha256": state.sha256_hex(state.canonical_json(receipt)),
            "result_sha256": receipt["result_sha256"],
            "tree_sha": receipt["tree_sha"],
            "unsigned_commit_sha": receipt["unsigned_commit_sha"],
            "validation_definition": receipt["validation_definition"],
            "toolchain_sha256": receipt["toolchain_sha256"],
            "validator_run_id": observation.receipt_run_id,
            "validation_attempts": _attempt(view, "validation"),
        }
        if "remediation" in receipt:
            # ADR 0039 L5/L6: the proof group reaches the anchored Issue ledger, so the publisher and every later
            # reader bind the same proven findings, tests and promotion digest.
            evidence["remediation"] = dict(receipt["remediation"])
        return target, evidence
    if target == state.PUBLISHED:
        validated = view.evidence[state.VALIDATED]
        return target, {
            "writer_login": configuration.writer.login,
            "publication_identity": state.publication_identity(
                repository_id=configuration.repository_id,
                issue_number=view.records[0]["issue_number"],
                authorization_id=view.authorization_id,
                base_sha=bound["base_sha"],
                task_scope_sha256=bound["task_scope_sha256"],
                execution_id=view.execution_id,
                result_sha256=validated["result_sha256"],
                tree_sha=validated["tree_sha"],
                unsigned_commit_sha=validated["unsigned_commit_sha"],
                control_sha=bound["control_sha"],
                writer_login=configuration.writer.login,
            ),
            "head_sha": facts.remote_branch_head,
            "commit_verified": True,
            "publish_attempts": _attempt(view, "publication"),
            "deadline_completed_at": _timestamp(now + COMPLETION_DEADLINE),
        }
    if target == state.COMPLETED:
        pr = observation.pull_request
        if pr is None or observation.preflight_run_id is None:
            return None
        return target, {
            "pull_request_number": int(pr["number"]),
            "pull_request_node_id": str(pr["node_id"]),
            "pull_request_head_sha": str((pr.get("head") or {}).get("sha")),
            "draft": True,
            "preflight_run_id": observation.preflight_run_id,
            "preflight_conclusion": "success",
        }
    raise ValueError(f"no evidence builder for {target}")


def _ruff_failure_evidence(
    github: GitHub, configuration: Configuration, observation: Observation
) -> dict[str, Any] | None:
    """ADR 0039 L10: the verified refusal, bound to the validator job that produced it, for the signed record."""

    receipt, run_id = observation.facts.receipt, observation.receipt_run_id
    if not isinstance(receipt, Mapping) or run_id is None:
        return None
    job, _ = _job(github, configuration.repository, run_id, "validate")
    if (
        job is None
        or job.get("status") != "completed"
        or job.get("conclusion") != "success"
        or type(job.get("id")) is not int
        or type(job.get("run_attempt")) is not int
        or int(job["run_attempt"]) < 1
    ):
        return None
    group = receipt["ruff_failure"]
    return {
        "result_sha256": group["result_sha256"],
        "validator_run_id": run_id,
        "validator_run_attempt": int(job["run_attempt"]),
        "validator_job_id": int(job["id"]),
        "diagnostics_sha256": group["diagnostics_sha256"],
        "diagnostics": [dict(item) for item in group["diagnostics"]],
    }


def step(
    *,
    github: GitHub,
    configuration: Configuration,
    store: state.GitLedgerStore,
    signing_key: Ed25519PrivateKey,
    writer: Writer,
    issue: int,
    clock: Callable[[], datetime],
    executor_advisory_code: str | None = None,
    executor_stderr_category: str | None = None,
    executor_probe_category: str | None = None,
    fallback_attestation_sha256: str | None = None,
    executor_canary_refusal: Mapping[str, Any] | None = None,
    fallback_model: Mapping[str, Any] | None = None,
    new_nonce: Callable[[], str] = lambda: secrets.token_hex(32),
    chain: bool = True,
) -> state.Decision:
    """Run ``advance`` once for the Issue's active authorization and record its decision.

    The only chained continuation is the one that follows ``abandon_resume`` (see below); it never chains again.
    """

    require_anchor(github, configuration, state.ledger_ref(issue))
    provenance = run_provenance(github, configuration)
    _, ledger_view = load_ledger(store, configuration, provenance, issue)
    if ledger_view.active is None:
        return state.Decision("noop", reason="no active authorization")
    view = ledger_view.authorizations[ledger_view.active]
    moment = clock()
    now = _timestamp(moment)
    observation = observe(
        github,
        configuration,
        view,
        now=now,
        executor_advisory_code=executor_advisory_code,
        executor_stderr_category=executor_stderr_category,
        executor_probe_category=executor_probe_category,
        executor_canary_refusal=executor_canary_refusal,
    )
    decision = state.advance(view, observation.facts)
    ledger = Ledger(store, configuration, provenance, signing_key, writer, issue)
    role = writer.role
    if decision.action == "freeze":
        raise Frozen(decision.code or "STATE_ROLLBACK_SUSPECTED", decision.reason)
    if decision.action == "fail":
        assert decision.code is not None
        evidence: dict[str, Any] = {"code": decision.code, "failed_from_state": view.state}
        if decision.code == state.VALIDATOR_RECOVERY_TRIGGER:
            ruff_failure = _ruff_failure_evidence(github, configuration, observation)
            if ruff_failure is None:  # unprovable job identity: the narrow class is withheld, never guessed
                decision = state.Decision("fail", code="PRE_PUSH_SAFETY_FAILED")
                evidence["code"] = decision.code
            else:
                evidence["ruff_failure"] = ruff_failure
        ledger.append(
            view.authorization_id,
            kind="transition",
            target=state.FAILED,
            evidence=evidence,
            now=now,
        )
        return decision
    if decision.action == "checkpoint":
        if role not in {"bind", "reconcile"}:
            return state.Decision("noop", reason="role cannot bind a stage checkpoint")
        assert decision.evidence_hint is not None and not isinstance(
            observation.facts.checkpoint_artifacts, type(state.UNKNOWN)
        )
        artifact = next(
            a for a in observation.facts.checkpoint_artifacts if a.artifact_id == decision.evidence_hint["artifact_id"]
        )
        if observation.executor_job_id is None:
            return state.Decision("noop", reason="stage executor job not definitively observed")
        evidence = _bound_stage_checkpoint(
            github, configuration, view, artifact, observation.executor_job_id, fallback_attestation_sha256
        )
        ledger.append(view.authorization_id, kind="stage_checkpoint", target=view.state, evidence=evidence, now=now)
        # The next stage is part of the same signed plan. Re-derive it from
        # the authenticated ledger and bind a fresh nonce, never reuse a run.
        if chain:
            return step(
                github=github,
                configuration=configuration,
                store=store,
                signing_key=signing_key,
                writer=writer,
                issue=issue,
                clock=clock,
                new_nonce=new_nonce,
                chain=False,
            )
        return decision
    if decision.action == "transition":
        built = _evidence(
            decision,
            view,
            observation,
            github=github,
            configuration=configuration,
            now=moment,
            fallback_attestation_sha256=fallback_attestation_sha256,
            fallback_model=fallback_model,
        )
        if built is None:
            return state.Decision("noop", reason="transition evidence not conforming yet")
        target, evidence = built
        if role not in state.WRITER_ROLES[target]:
            return state.Decision("noop", reason=f"{role} does not write {target}")
        ledger.append(view.authorization_id, kind="transition", target=target, evidence=evidence, now=now)
        return decision if target == decision.target_state else state.Decision("fail", code=evidence["code"])
    if decision.action in {"resume", "redispatch", "abandon_resume"} and role not in state.RESUME_ROLES:
        return state.Decision("noop", reason=f"{role} does not manage resumes")
    if view.staged_execution and decision.stage == "fallback" and decision.action in {"resume", "redispatch"}:
        live = definitive(github.get(f"/repos/{configuration.repository}/issues/{issue}"))
        if not isinstance(live, Mapping) or not isinstance(live.get("labels"), list):
            raise FactsUnavailable("governing Issue facts unavailable before stage dispatch")
        claims = view.binding("claims")
        labels = {item.get("name") for item in live["labels"] if isinstance(item, Mapping)}
        refusal = None
        if live.get("state") != "open" or "pull_request" in live:
            refusal = "ISSUE_CLOSED"
        elif claims["label"] not in labels:
            refusal = "OWNER_WITHDREW"
        elif (
            state.sha256_hex(str(live.get("title") or "").encode()) != claims["title_sha256"]
            or state.sha256_hex(str(live.get("body") or "").encode()) != claims["body_sha256"]
        ):
            refusal = "ISSUE_CHANGED_AFTER_AUTHORIZATION"
        if refusal:
            ledger.append(
                view.authorization_id,
                kind="transition",
                target=state.FAILED,
                evidence={"code": refusal, "failed_from_state": view.state},
                now=now,
            )
            return state.Decision("fail", code=refusal)
    if decision.action == "resume":
        assert decision.stage is not None
        nonce = new_nonce()
        ledger.append(
            view.authorization_id,
            kind="resume_requested",
            target=view.state,
            evidence={
                "stage": decision.stage,
                "nonce": nonce,
                "attempt": _attempt(view, decision.stage),
                "dispatched_at": now,
            },
            now=now,
        )
        _dispatch_resume(github, issue, view.authorization_id, decision.stage, nonce)
        return decision
    if decision.action == "redispatch":
        assert view.pending_resume is not None and decision.stage is not None
        _dispatch_resume(github, issue, view.authorization_id, decision.stage, view.pending_resume["nonce"])
        return decision
    if decision.action == "abandon_resume":
        assert view.pending_resume is not None
        ledger.append(
            view.authorization_id,
            kind="resume_abandoned",
            target=view.state,
            evidence={"nonce": view.pending_resume["nonce"], "reason": "run_concluded_without_output"},
            now=now,
        )
        if chain:
            # The abandonment consumed the attempt and only cleared the pending resume. The next decision (the next
            # bounded attempt, or the exhausted-cap terminal failure) is already determined by the signed ledger, so
            # take it now instead of waiting for the next scheduled observer. It is re-derived from fresh facts, and
            # the append above is a CAS: a concurrent observer that took it first makes this a no-op.
            return step(
                github=github,
                configuration=configuration,
                store=store,
                signing_key=signing_key,
                writer=writer,
                issue=issue,
                clock=clock,
                executor_advisory_code=executor_advisory_code,
                executor_stderr_category=executor_stderr_category,
                executor_probe_category=executor_probe_category,
                fallback_attestation_sha256=fallback_attestation_sha256,
                executor_canary_refusal=executor_canary_refusal,
                fallback_model=fallback_model,
                new_nonce=new_nonce,
                chain=False,
            )
        return decision
    return decision


def owner_decision(
    *,
    github: GitHub,
    configuration: Configuration,
    store: state.GitLedgerStore,
    signing_key: Ed25519PrivateKey,
    writer: Writer,
    issue: int,
    decision: str,
    clock: Callable[[], datetime],
    new_nonce: Callable[[], str] = lambda: secrets.token_hex(32),
) -> state.Decision:
    """ADR 0041 F1: the owner's explicit approval requests one fallback run; the owner's rejection withdraws it.

    The request has no deadline and holds no runner while it waits. Approval records a nonce-bound resume before
    dispatching it, exactly like every other resume. Rejection is refused while an approved run is in flight, because
    Codex may already be running there; that run's own outcome then decides.
    """

    if decision not in FALLBACK_DECISIONS or writer.role != "owner-decision":
        raise ControlRefused("MISSING_CONFIGURATION", "unknown fallback decision or writer")
    require_anchor(github, configuration, state.ledger_ref(issue))
    provenance = run_provenance(github, configuration)
    _, ledger_view = load_ledger(store, configuration, provenance, issue)
    if ledger_view.active is None:
        return state.Decision("noop", reason="no active authorization")
    view = ledger_view.authorizations[ledger_view.active]
    if view.state != state.FALLBACK_AUTHORIZED:
        return state.Decision("noop", reason="no fallback awaits an owner decision")
    ledger = Ledger(store, configuration, provenance, signing_key, writer, issue)
    now = _timestamp(clock())
    if view.pending_resume is not None:
        return state.Decision("noop", reason="an owner-approved fallback run is already pending or in flight")
    if decision == "reject":
        ledger.append(
            view.authorization_id,
            kind="transition",
            target=state.FAILED,
            evidence={"code": "OWNER_WITHDREW", "failed_from_state": view.state},
            now=now,
        )
        return state.Decision("fail", code="OWNER_WITHDREW")
    nonce = new_nonce()
    ledger.append(
        view.authorization_id,
        kind="resume_requested",
        target=view.state,
        evidence={"stage": "fallback", "nonce": nonce, "attempt": _attempt(view, "fallback"), "dispatched_at": now},
        now=now,
    )
    _dispatch_resume(github, issue, view.authorization_id, "fallback", nonce)
    return state.Decision("resume", stage="fallback")


def _dispatch_resume(github: GitHub, issue: int, authorization_id: str, stage: str, nonce: str) -> None:
    # A lost dispatch is recovered by the grace-period redispatch with the same nonce; never by a new nonce.
    github.dispatch(
        Path(LIFECYCLE_WORKFLOW).name,
        {"issue": str(issue), "authorization_id": authorization_id, "stage": stage, "nonce": nonce},
    )


def bind_resume(
    *,
    github: GitHub,
    configuration: Configuration,
    store: state.GitLedgerStore,
    signing_key: Ed25519PrivateKey,
    writer: Writer,
    issue: int,
    authorization_id: str,
    stage: str,
    nonce: str,
    clock: Callable[[], datetime],
) -> str:
    """The resume run claims its nonce by CAS and returns the bound ``control_sha`` it must check out.

    A duplicate dispatch, a stale nonce or a run for another authorization refuses without writing.
    """

    require_anchor(github, configuration, state.ledger_ref(issue))
    provenance = run_provenance(github, configuration)
    _, ledger_view = load_ledger(store, configuration, provenance, issue)
    view = ledger_view.authorizations.get(authorization_id)
    pending = None if view is None else view.pending_resume
    if (
        view is None
        or ledger_view.active != authorization_id
        or pending is None
        or pending["nonce"] != nonce
        or pending["stage"] != stage
        or pending["bound_run_id"] is not None
    ):
        raise ControlRefused("RERUN_REFUSED", "no unbound pending resume carries this nonce")
    control_sha = str(view.binding("control_sha"))
    compare = definitive(github.get(f"/repos/{configuration.repository}/compare/{control_sha}...main"))
    if not isinstance(compare, Mapping) or compare.get("status") not in ("ahead", "identical"):
        Ledger(store, configuration, provenance, signing_key, writer, issue).append(
            authorization_id,
            kind="transition",
            target=state.FAILED,
            evidence={"code": "CONTROL_SHA_NOT_ON_MAIN", "failed_from_state": view.state},
            now=_timestamp(clock()),
        )
        raise ControlRefused("CONTROL_SHA_NOT_ON_MAIN", "the bound control commit is no longer on main")
    Ledger(store, configuration, provenance, signing_key, writer, issue).append(
        authorization_id,
        kind="resume_bound",
        target=view.state,
        evidence={"nonce": nonce, "run_id": writer.run_id},
        now=_timestamp(clock()),
    )
    return control_sha


__all__ = [
    "COMPLETION_DEADLINE",
    "MAX_REMEDIATION_FINDINGS",
    "Configuration",
    "ControlRefused",
    "SourceHandlingRoot",
    "FactsUnavailable",
    "Frozen",
    "GitHub",
    "GitHubRest",
    "Observation",
    "Read",
    "RemediationCandidate",
    "Writer",
    "WRITERS",
    "ReviewThread",
    "ResolutionProof",
    "bind_resume",
    "owner_decision",
    "dispatch_remediation",
    "eligible_preflight_recovery",
    "eligible_validator_recovery",
    "eligible_timeout_recovery",
    "eligible_remediation",
    "classify_preflight_log",
    "lineage_branch_unpublished",
    "PreflightFailureClass",
    "PreflightRecoveryCandidate",
    "exact_head_proof",
    "resolve_thread",
    "review_threads",
    "load_configuration",
    "observe",
    "outcome_artifact_name",
    "remote_head_conforms",
    "require_anchor",
    "run_provenance",
    "step",
]
