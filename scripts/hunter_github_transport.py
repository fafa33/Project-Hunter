"""Shared bounded-retry GitHub API transport for the Hunter governance surface.

Every GitHub request made by the Hunter governance controllers
(``hunter_merge_readiness``, ``hunter_draft_promotion_signal``,
``hunter_governance_review``, ``hunter_governance_preflight``) crosses one
boundary defined here so that transient or transport-layer GitHub failures are
classified, retried with bounded deterministic backoff, and -- after
exhaustion -- raised as a typed :class:`GitHubUnavailable` outcome instead of
being misread as a semantic governance result.

Classification invariants:

- ``429/500/502/503/504`` are transient and retryable.
- ``403`` is retryable only when GitHub explicitly reports API rate-limit exhaustion; ordinary permission-denied 403 remains permanent.
- A ``404`` whose body is the GitHub node-resolution inconsistency
  ("Could not resolve to a node with the global id ...") is an
  infrastructure/data-resolution failure: retryable with the same bounded
  policy, and never treated as "no data", "no reviews", or "no blockers".
- Any other ``404`` (and every other non-transient HTTP status) is permanent
  and is never retried.
- Transport failures (timeouts, connection refusal/reset, DNS) are transient
  and retryable.
- A provider rate-limit delay is never shortened; if it exceeds the
  bounded retry policy, leave recovery to a later eligible wake.
- After bounded exhaustion a :class:`GitHubUnavailable` is raised carrying
  the typed unavailable category; callers must fail closed on it.
"""

from __future__ import annotations

import atexit
import hashlib
import hmac
import json
import os
import re
import signal
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any

TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
RATE_LIMIT_403_PATTERNS = (re.compile(r"(?:api|secondary) rate limit (?:exceeded|hit)", re.IGNORECASE),)

# GitHub's REST API occasionally answers a live repository object with a 404
# whose body explains that an internal node reference cannot be resolved
# ("Could not resolve to a node with the global id of 'PR_...'"). That is an
# infrastructure/data-resolution inconsistency, not a genuine "not found".
# The same marker can appear inside GraphQL error payloads.
NODE_RESOLUTION_404_PATTERNS = (re.compile(r"could not resolve to a node with the global id", re.IGNORECASE),)

DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_BASE_DELAY_SECONDS = 1.0
DEFAULT_MAX_DELAY_SECONDS = 8.0
# Maximum server cooldown we'll wait before treating as permanent exhaustion.
# GitHub's rate-limit reset can be 3600s (1 hour); CI runs must bound this.
MAX_SERVER_COOLDOWN_SECONDS = 300

_REQUEST_TIMEOUT_SECONDS = 30

_REST_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "Content-Type": "application/json",
}


class RequestDeadlineExceeded(BaseException):
    """Hard deadline, deliberately not swallowed by provider Exception handlers.

    An interrupted mutation may have succeeded remotely. Only its caller can
    decide whether a confirmed invocation exists; this is never an HTTP retry.
    """


_REQUEST_DEADLINE: ContextVar[tuple[float, Callable[[], float]] | None] = ContextVar(
    "hunter_request_deadline", default=None
)


def bounded_timeout(seconds: float) -> float:
    """Clamp a socket timeout to the active attempt's remaining wall budget."""
    active = _REQUEST_DEADLINE.get()
    if active is None:
        return seconds
    remaining = active[0] - active[1]()
    if remaining <= 0:
        raise RequestDeadlineExceeded("reviewer request deadline exceeded")
    return min(seconds, remaining)


@contextmanager
def request_deadline(deadline: float, *, clock: Callable[[], float] = time.monotonic) -> Iterator[None]:
    """Bound the entire operation, including DNS, body reads and retry sleeps.

    Socket timeouts alone bound inactivity, not slow response bodies. The
    trusted Linux collector uses a main-thread POSIX timer for a total bound.
    Unsupported execution fails closed. Nested timers preserve the outer bound.
    """
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "setitimer"):
        raise RuntimeError("hard request deadlines require the POSIX main thread")
    remaining = deadline - clock()
    if remaining <= 0:
        raise RequestDeadlineExceeded("reviewer request deadline exceeded")
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    entered = time.monotonic()

    def expired(_signum: int, _frame: Any) -> None:
        raise RequestDeadlineExceeded("reviewer request deadline exceeded")

    token = _REQUEST_DEADLINE.set((deadline, clock))
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, min(remaining, previous_timer[0]) if previous_timer[0] else remaining)
    try:
        yield
        bounded_timeout(1)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        _REQUEST_DEADLINE.reset(token)
        if previous_timer[0]:
            signal.setitimer(
                signal.ITIMER_REAL,
                max(0.000001, previous_timer[0] - (time.monotonic() - entered)),
                previous_timer[1],
            )


class GitHubRequestError(RuntimeError):
    """A classified GitHub request failure.

    ``category`` is one of ``"transient"``, ``"node-resolution"``,
    ``"transport"``, or ``"permanent"``. Only the first three are retryable.
    """

    def __init__(
        self,
        message: str,
        *,
        category: str,
        status_code: int | None = None,
        retry_after: float | None = None,
        quota_exhausted: bool = False,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.status_code = status_code
        self.retry_after = retry_after
        self.quota_exhausted = quota_exhausted

    @property
    def retryable(self) -> bool:
        return self.category in {"transient", "node-resolution", "transport"}


class GitHubUnavailable(GitHubRequestError):
    """Bounded retries were exhausted; the GitHub infrastructure is unavailable.

    This is the typed fail-closed outcome. It never implies a semantic
    approval, readiness, review verdict, or blocker: callers must distinguish
    it from every semantic result.
    """

    def __init__(self, what: str, *, attempts: int, last: GitHubRequestError) -> None:
        super().__init__(
            f"{what} unavailable after {attempts} attempts: {last}",
            category="unavailable",
            status_code=last.status_code,
        )
        self.attempts = attempts
        self.last = last


@dataclass(frozen=True)
class RetryPolicy:
    """Deterministic bounded backoff suitable for CI runs."""

    attempts: int = DEFAULT_RETRY_ATTEMPTS
    base_delay_seconds: float = DEFAULT_BASE_DELAY_SECONDS
    max_delay_seconds: float = DEFAULT_MAX_DELAY_SECONDS

    def delay_seconds(self, attempt: int) -> float:
        return min(self.base_delay_seconds * (2 ** max(attempt - 1, 0)), self.max_delay_seconds)


# Module-level singleton so argument defaults never perform a function call.
DEFAULT_RETRY_POLICY = RetryPolicy()


def _http_date_timestamp(value: str) -> float | None:
    try:
        date = parsedate_to_datetime(value)
        return date.timestamp() if date.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def parse_retry_after(headers: Mapping[str, str] | None) -> float | None:
    """Parse server delay-seconds or HTTP-date without shortening the cooldown."""
    if not headers:
        return None
    normalized = {key.lower(): value for key, value in headers.items()}
    value = normalized.get("retry-after", "").strip()
    if re.fullmatch(r"[0-9]+", value):
        digits = value.lstrip("0") or "0"
        return float(digits) if len(digits) <= 12 else float("inf")
    target = _http_date_timestamp(value)
    if target is None:
        return None
    now = time.time()
    server = _http_date_timestamp(normalized.get("date", ""))
    # Clock skew (or transit time) must not shorten the provider's interval.
    reference = min(now, server) if server is not None else now
    return max(0.0, target - reference)


def _read_http_error_body(exc: urllib.error.HTTPError) -> str:
    try:
        return (exc.read().decode("utf-8", errors="replace") or "").strip()
    except Exception:
        return ""


def classify_http_error(exc: urllib.error.HTTPError) -> GitHubRequestError:
    """Classify a raw HTTPError into a typed, retryable or permanent error."""
    body = _read_http_error_body(exc)
    code = exc.code
    if code in TRANSIENT_STATUS_CODES or (
        code == 403 and any(pattern.search(body) for pattern in RATE_LIMIT_403_PATTERNS)
    ):
        return GitHubRequestError(
            f"GitHub HTTP {code}: {body[:200] or 'no response body'}",
            category="transient",
            status_code=code,
            retry_after=parse_retry_after(exc.headers),
            quota_exhausted=code in {403, 429}
            and (
                "api rate limit exceeded for installation" in body.lower()
                or (exc.headers is not None and exc.headers.get("X-RateLimit-Remaining") == "0")
            ),
        )
    if code == 404 and any(pattern.search(body) for pattern in NODE_RESOLUTION_404_PATTERNS):
        return GitHubRequestError(
            f"GitHub node-resolution 404: {body[:200]}",
            category="node-resolution",
            status_code=404,
            retry_after=parse_retry_after(exc.headers),
        )
    return GitHubRequestError(
        f"GitHub HTTP {code}: {body[:200] or 'no response body'}",
        category="permanent",
        status_code=code,
    )


def classify_transport_error(exc: urllib.error.URLError) -> GitHubRequestError:
    """Classify a transport-layer failure (timeout, connection, DNS) as transient."""
    reason = getattr(exc, "reason", None)
    return GitHubRequestError(
        f"GitHub transport error: {reason or exc}",
        category="transport",
    )


def classify_cli_failure(detail: str) -> GitHubRequestError:
    """Classify a failing ``gh``/external CLI invocation from its diagnostics.

    ``gh api`` failures print ``HTTP <code>`` (or ``HTTP/1.1 <code>``) in
    stderr; the node-resolution 404 marker can appear there too. Anything
    else is permanent.
    """
    status_match = re.search(r"\bHTTP(?:/[0-9.]+)?\s+(?P<code>[0-9]{3})\b", detail, re.IGNORECASE)
    code = int(status_match.group("code")) if status_match else None
    if code in TRANSIENT_STATUS_CODES or (
        code == 403 and any(pattern.search(detail) for pattern in RATE_LIMIT_403_PATTERNS)
    ):
        return GitHubRequestError(
            f"GitHub HTTP {code}: {detail[:200]}",
            category="transient",
            status_code=code,
            quota_exhausted=code in {403, 429} and "api rate limit exceeded for installation" in detail.lower(),
        )
    if code == 404 and any(pattern.search(detail) for pattern in NODE_RESOLUTION_404_PATTERNS):
        return GitHubRequestError(
            f"GitHub node-resolution 404: {detail[:200]}", category="node-resolution", status_code=404
        )
    return GitHubRequestError(f"external command failed: {detail[:200]}", category="permanent", status_code=code)


_RETRY_ATTEMPT: ContextVar[int] = ContextVar("hunter_retry_attempt", default=1)


def execute_with_retry(
    fn: Callable[[], Any],
    *,
    what: str,
    policy: RetryPolicy = DEFAULT_RETRY_POLICY,
    sleeper: Callable[[float], None] = time.sleep,
) -> Any:
    """Run ``fn`` retrying transient failures with bounded deterministic backoff.

    Raises :class:`GitHubUnavailable` after ``policy.attempts`` attempts when
    every failure was retryable. Permanent failures are raised immediately.

    Rate-limit cooldowns outside the bounded policy produce typed unavailable
    immediately rather than sleeping too briefly or occupying a runner.
    """
    last_error: GitHubRequestError | None = None
    for attempt in range(1, policy.attempts + 1):
        try:
            bounded_timeout(_REQUEST_TIMEOUT_SECONDS)
            attempt_token = _RETRY_ATTEMPT.set(attempt)
            try:
                result = fn()
            finally:
                _RETRY_ATTEMPT.reset(attempt_token)
            bounded_timeout(_REQUEST_TIMEOUT_SECONDS)
            return result
        except GitHubRequestError as exc:
            last_error = exc
        except urllib.error.HTTPError as exc:
            last_error = classify_http_error(exc)
        except urllib.error.URLError as exc:
            last_error = classify_transport_error(exc)
        except json.JSONDecodeError as exc:
            last_error = GitHubRequestError(f"GitHub returned malformed JSON: {exc}", category="transport")

        bounded_timeout(_REQUEST_TIMEOUT_SECONDS)
        if not last_error.retryable:
            raise last_error
        # Never shorten an explicit provider cooldown to fit a local limit.
        # A throttle without a usable delay requires an eligible later wake.
        delay_hint = last_error.retry_after
        outside_budget = delay_hint is not None and not 0 <= delay_hint <= min(
            policy.max_delay_seconds, MAX_SERVER_COOLDOWN_SECONDS
        )
        if (
            last_error.quota_exhausted
            or outside_budget
            or (last_error.status_code in {403, 429} and delay_hint is None)
        ):
            # Stop retrying immediately (CI cannot wait out an hour-long cooldown),
            # but surface the typed fail-closed outcome so callers keep their
            # infrastructure-unavailable handling instead of treating the exhausted
            # API as a permanent semantic failure. Preserve the actual attempt count
            # and the original classified (transient) error as the cause.
            raise GitHubUnavailable(what, attempts=attempt, last=last_error)
        if attempt < policy.attempts:
            delay = last_error.retry_after
            if delay is None:
                delay = policy.delay_seconds(attempt)
            sleep_for = bounded_timeout(delay)
            if delay_hint is not None and sleep_for < delay:
                raise RequestDeadlineExceeded("provider cooldown exceeds the remaining request deadline")
            print(
                f"... {what} failed ({last_error.category}): {last_error}; "
                f"retrying in {delay:.1f}s (attempt {attempt}/{policy.attempts})"
            )
            sleeper(sleep_for)

    assert last_error is not None
    raise GitHubUnavailable(what, attempts=policy.attempts, last=last_error)


_USAGE: dict[tuple[str, str], dict[str, Any]] = {}
_USAGE_CREDENTIALS: dict[bytes, str] = {}
_USAGE_COMPONENTS = frozenset(
    {
        "hunter_candidate_admission",
        "hunter_codeql_bridge",
        "hunter_governance_preflight",
        "hunter_governance_review_v2",
        "hunter_merge_readiness_v2",
        "hunter_merge_readiness",
        "hunter_review_orchestrator",
        "hunter_readiness_handoff",
        "hunter_resolution_reconcile_ingress",
        "hunter_governance_shadow",
        "bootstrap_external_review_469",
    }
)
_USAGE_LOCK = threading.Lock()
_SEEN_GET_REQUESTS: set[bytes] = set()
_MAX_TRACKED_GET_REQUESTS = 8192
_BUCKET_NAMES = frozenset({"core", "graphql", "search", "code_search", "code_scanning_upload"})


def _api_operation(request: urllib.request.Request) -> str:
    """Fixed operation labels only. Never log URL values, headers, bodies or tokens."""
    parts = urllib.parse.urlsplit(request.full_url).path.strip("/").split("/")
    method = request.get_method()
    method = method if method in {"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"} else "OTHER"
    resource = "other"
    if parts == ["graphql"]:
        resource = "graphql"
    elif len(parts) >= 3 and parts[0] == "repos":
        path = parts[3:]
        if not path:
            resource = "repository"
        elif path[0] == "pulls":
            resource = (
                f"pull_{path[2]}"
                if len(path) >= 3 and path[2] in {"reviews", "comments", "files", "commits", "requested_reviewers"}
                else "pull_detail" if len(path) > 1 else "pull_list"
            )
        elif path[0] == "commits":
            resource = (
                f"commit_{path[2].replace('-', '_')}"
                if len(path) >= 3 and path[2] in {"status", "statuses", "check-runs", "pulls"}
                else "commit_detail"
            )
        elif path[0] == "actions":
            resource = (
                f"actions_{path[1]}"
                if len(path) > 1 and path[1] in {"runs", "jobs", "artifacts", "workflows"}
                else "actions_other"
            )
        elif path[0] in {"contents", "issues", "statuses", "rulesets", "check-runs", "compare", "git"}:
            resource = path[0].replace("-", "_")
    return f"{method} {resource}"


def _usage_credential(request: urllib.request.Request) -> str:
    """Called under _USAGE_LOCK. No credential identifier leaves this process."""
    auth = request.get_header("Authorization", "")
    if not auth:
        return "identity_unattributed"
    job_token = os.environ.get("GITHUB_TOKEN", "")
    if job_token and hmac.compare_digest(auth.encode(), f"Bearer {job_token}".encode()):
        return "actions_job_token"
    fingerprint = hashlib.sha256(auth.encode()).digest()
    label = _USAGE_CREDENTIALS.get(fingerprint)
    if label is not None:
        return label
    if len(_USAGE_CREDENTIALS) >= _MAX_TRACKED_CORE_CREDENTIALS:
        return "identity_unattributed"
    label = f"other_credential_{len(_USAGE_CREDENTIALS) + 1}"
    _USAGE_CREDENTIALS[fingerprint] = label
    return label


def _api_usage_row(key: tuple[str, str]) -> dict[str, Any]:
    """Get the counters while the usage lock is held."""
    return _USAGE.setdefault(key, {"attempts": 0, "responses": 0, "http_statuses": {}, "retry_attempts": 0})


def _count_budget_deferral(request: urllib.request.Request, reason: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    with _USAGE_LOCK:
        key = (_api_operation(request), _usage_credential(request))
        counts = _api_usage_row(key).setdefault("budget_deferrals", {})
        counts[reason] = counts.get(reason, 0) + 1


def _count_api_response(key: tuple[str, str], status: object, headers: Mapping[str, str] | None) -> None:
    with _USAGE_LOCK:
        bucket = _USAGE[key]
        bucket["responses"] += 1
        if type(status) is int and 100 <= status <= 599:
            codes = bucket["http_statuses"]
            codes[str(status)] = codes.get(str(status), 0) + 1
        if headers and key[1] != "identity_unattributed":
            resource = headers.get("X-RateLimit-Resource")
            if resource in _BUCKET_NAMES:
                sample: dict[str, int] = {}
                for metric in ("limit", "remaining", "used", "reset"):
                    value = headers.get(f"X-RateLimit-{metric.title()}", "")
                    if isinstance(value, str) and len(value) <= 16 and value.isascii() and value.isdecimal():
                        sample[metric] = int(value)
                if sample:
                    bucket.setdefault("quota_by_resource", {})[resource] = sample


def emit_api_usage_summary() -> None:
    """Emit measured transport traffic as job diagnostics, not canonical proof."""
    with _USAGE_LOCK:
        if not _USAGE:
            return
        component = os.path.basename(sys.argv[0]).removesuffix(".py") if sys.argv else ""
        rows = [
            {
                "operation": operation,
                "credential": credential,
                "component": component if component in _USAGE_COMPONENTS else "unattributed",
                **row,
            }
            for (operation, credential), row in sorted(_USAGE.items())
        ]
        _USAGE.clear()
        _SEEN_GET_REQUESTS.clear()
        _USAGE_CREDENTIALS.clear()
    record = {
        "workflow": os.environ.get("GITHUB_WORKFLOW", "")[:120],
        "job": os.environ.get("GITHUB_JOB", "")[:120],
        "run_id": os.environ.get("GITHUB_RUN_ID", "")[:32],
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "")[:8],
        "operations": rows,
    }
    # Keep stdout-compatible CLI protocols and GitHub workflow outputs untouched.
    print("[Hunter GitHub API usage] " + json.dumps(record, sort_keys=True), file=sys.stderr)


atexit.register(emit_api_usage_summary)


# Continuity only within this process. State is never serialized or treated as proof.
# Deliberately recognize only the narrow GitHub REST paths whose core bucket is known.
_CORE_REPO_QUOTA_PATH = re.compile(
    r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:pulls(?:/[1-9][0-9]*)?|statuses/[0-9a-f]{40})"
)
# Trusted proof reads only this narrow Actions job-list surface.
_CORE_PROOF_JOB_LIST_PATH = re.compile(
    r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[1-9][0-9]*/" r"(?:attempts/[1-9][0-9]*/)?jobs"
)
_CORE_RECOVERY_READ_PATH = re.compile(
    r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:commits/[0-9a-f]{40}/(?:check-runs|status|statuses)|actions/runs/[1-9][0-9]*)"
)
# Issue conversation and pull-review comment listings used by the trusted
# readers. No comment writes, replies or unrelated paths enter this surface.
_CORE_REVIEW_COMMENT_READ_PATH = re.compile(
    r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/"
    r"(?:issues/[1-9][0-9]*/comments|pulls/[1-9][0-9]*/(?:reviews/[1-9][0-9]*/)?comments)"
)
_CORE_RESET_BY_CREDENTIAL: dict[bytes, int] = {}
_CORE_RESERVE_SAMPLE: dict[bytes, tuple[int, int]] = {}
_CORE_RESET_LOCK = threading.Lock()
_MAX_TRACKED_CORE_CREDENTIALS = 64


def _reconcile_marker(request: urllib.request.Request) -> str:
    """Return the private stop-file path only for the current job credential and repo."""
    url = urllib.parse.urlsplit(request.full_url)
    marker = os.environ.get("HUNTER_RECONCILE_CORE_RESET_FILE", "")
    runner_temp = os.environ.get("RUNNER_TEMP", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    prefix = f"/repos/{repository}"
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or not marker
        or not runner_temp
        or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None
        or not token
        or not os.path.isabs(marker)
        or os.path.realpath(os.path.dirname(marker)) != os.path.realpath(runner_temp)
        or (url.scheme, url.netloc) != ("https", "api.github.com")
        or not (url.path == prefix or url.path.startswith(prefix + "/"))
        or not hmac.compare_digest(request.get_header("Authorization", "").encode(), f"Bearer {token}".encode())
    ):
        return ""
    return marker


def _reconcile_job_request(request: urllib.request.Request) -> bool:
    return os.environ.get("GITHUB_WORKFLOW") == "Hunter Governance Review Reconcile" and bool(
        _reconcile_marker(request)
    )


def _read_reconcile_core_reset(request: urllib.request.Request) -> bool:
    if not _reconcile_job_request(request):
        return False
    try:
        fd = os.open(_reconcile_marker(request), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077):
                return False
            line = os.read(fd, 64).split(b"\n", 1)[0]
            now = time.time()
            return bool(re.fullmatch(rb"[0-9]{1,12}", line) and now < int(line) <= now + 7200)
        finally:
            os.close(fd)
    except OSError:
        return False


def _core_credential(request: urllib.request.Request) -> bytes | None:
    url = urllib.parse.urlsplit(request.full_url)
    if url.scheme != "https" or url.netloc != "api.github.com":
        return None
    method = request.get_method()
    known_core = (method in {"GET", "POST"} and _CORE_REPO_QUOTA_PATH.fullmatch(url.path) is not None) or (
        method == "GET"
        and (
            _CORE_PROOF_JOB_LIST_PATH.fullmatch(url.path) is not None
            or _CORE_RECOVERY_READ_PATH.fullmatch(url.path) is not None
            or _CORE_REVIEW_COMMENT_READ_PATH.fullmatch(url.path) is not None
        )
    )
    # Same-job REST reads and mutations share the confirmed core stop.
    if not known_core and not (method in {"GET", "POST"} and _reconcile_job_request(request)):
        return None
    auth = request.get_header("Authorization", "")
    if not isinstance(auth, str) or not auth.startswith("Bearer ") or not auth[7:]:
        return None
    return hashlib.sha256(auth.encode("utf-8")).digest()


def _confirmed_core_reset(status: object, headers: Mapping[str, str] | None) -> int | None:
    if (
        type(status) is not int
        or not (200 <= status < 300 or status in {301, 302, 303, 307, 308, 403, 429})
        or not headers
        or headers.get("X-RateLimit-Resource") != "core"
        or headers.get("X-RateLimit-Remaining") != "0"
    ):
        return None
    raw = headers.get("X-RateLimit-Reset", "")
    if not isinstance(raw, str) or re.fullmatch(r"[0-9]{1,12}", raw) is None:
        return None
    epoch = int(raw)
    now = time.time()
    return epoch if now < epoch <= now + 7200 else None


def _report_reconcile_core_reset(request: urllib.request.Request, reset: int) -> None:
    """Emit an invocation-local stop hint, never a proof or a shared quota lease."""
    marker = _reconcile_marker(request)
    if not marker:
        return
    try:
        # The trusted shell pre-creates this private file in the runner's temp directory.
        fd = os.open(marker, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077:
                os.write(fd, f"{reset}\n".encode("ascii"))
        finally:
            os.close(fd)
    except OSError:
        # Retain the original typed unavailable outcome even if local signaling fails.
        print("[Hunter GitHub API usage] Reconcile quota hint unavailable", file=sys.stderr)


def _record_core_reset(
    request: urllib.request.Request, credential: bytes | None, status: object, headers: Mapping[str, str] | None
) -> None:
    if credential is None or (reset := _confirmed_core_reset(status, headers)) is None:
        return
    with _CORE_RESET_LOCK:
        if credential in _CORE_RESET_BY_CREDENTIAL or len(_CORE_RESET_BY_CREDENTIAL) < _MAX_TRACKED_CORE_CREDENTIALS:
            _CORE_RESET_BY_CREDENTIAL[credential] = max(reset, _CORE_RESET_BY_CREDENTIAL.get(credential, 0))
    _report_reconcile_core_reset(request, reset)


def _record_core_reserve_sample(credential: bytes | None, status: object, headers: Mapping[str, str] | None) -> None:
    if (
        credential is None
        or type(status) is not int
        or not 200 <= status < 300
        or not headers
        or headers.get("X-RateLimit-Resource") != "core"
    ):
        return
    reset = headers.get("X-RateLimit-Reset", "")
    remaining = headers.get("X-RateLimit-Remaining", "")
    if not all(isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}", value) for value in (reset, remaining)):
        return
    now = time.time()
    epoch, available = int(reset), int(remaining)
    if not now < epoch <= now + 7200:
        return
    with _CORE_RESET_LOCK:
        for key, (until, _) in tuple(_CORE_RESERVE_SAMPLE.items()):
            if until <= now:
                del _CORE_RESERVE_SAMPLE[key]
        previous = _CORE_RESERVE_SAMPLE.get(credential)
        if previous is None and len(_CORE_RESERVE_SAMPLE) >= _MAX_TRACKED_CORE_CREDENTIALS:
            return
        if previous is not None:
            if previous[0] > epoch:
                return
            if previous[0] == epoch:
                available = min(available, previous[1])
        _CORE_RESERVE_SAMPLE[credential] = (epoch, available)


@contextmanager
def _observed_urlopen(
    request: urllib.request.Request, *, core_reserve: int = 0, opener: Callable[..., Any] | None = None
) -> Iterator[Any]:
    if _read_reconcile_core_reset(request):
        _count_budget_deferral(request, "confirmed_core_exhaustion")
        raise GitHubUnavailable(
            "GitHub REST core bucket",
            attempts=0,
            last=GitHubRequestError(
                "confirmed job quota exhausted until provider reset",
                category="transient",
                quota_exhausted=True,
            ),
        )
    credential = _core_credential(request)
    if credential is not None:
        with _CORE_RESET_LOCK:
            now = time.time()
            for key, until in tuple(_CORE_RESET_BY_CREDENTIAL.items()):
                if until <= now:
                    del _CORE_RESET_BY_CREDENTIAL[key]
            if credential in _CORE_RESET_BY_CREDENTIAL:
                _count_budget_deferral(request, "confirmed_core_exhaustion")
                raise GitHubUnavailable(
                    "GitHub REST core bucket",
                    attempts=0,
                    last=GitHubRequestError(
                        "confirmed quota exhausted until provider reset",
                        category="transient",
                        quota_exhausted=True,
                    ),
                )
            sample = _CORE_RESERVE_SAMPLE.get(credential)
            if core_reserve and sample is not None and now < sample[0] and sample[1] <= core_reserve:
                _count_budget_deferral(request, "protected_core_reserve")
                raise GitHubUnavailable(
                    "optional GitHub REST core read",
                    attempts=0,
                    last=GitHubRequestError("observed capacity reserved for essential work", category="unavailable"),
                )
            if sample is not None and now < sample[0] and sample[1] > 0:
                # Reserve the slot before releasing the lock. A timeout does not
                # establish that GitHub did not charge the request.
                _CORE_RESERVE_SAMPLE[credential] = (sample[0], sample[1] - 1)
    url = urllib.parse.urlsplit(request.full_url)
    tracked = os.environ.get("GITHUB_ACTIONS") == "true" and url.scheme == "https" and url.netloc == "api.github.com"
    # Reject known expired requests before counting a transport handoff.
    # An admitted handoff is not necessarily a network request or provider charge.
    try:
        timeout = bounded_timeout(_REQUEST_TIMEOUT_SECONDS)
    except RequestDeadlineExceeded:
        if tracked:
            _count_budget_deferral(request, "request_deadline_exhausted")
        raise
    key = ("", "")
    if tracked:
        with _USAGE_LOCK:
            key = (_api_operation(request), _usage_credential(request))
            bucket = _api_usage_row(key)
            bucket["attempts"] += 1
            if _RETRY_ATTEMPT.get() > 1:
                bucket["retry_attempts"] += 1
            if request.get_method() == "GET" and request.data is None:
                # The fingerprint is process-local and never emitted. Include query
                # and headers so different pages and credentials are not conflated.
                identity = json.dumps(
                    (request.full_url, sorted((k.lower(), v) for k, v in request.header_items()))
                ).encode("utf-8")
                fingerprint = hashlib.sha256(identity).digest()
                if fingerprint in _SEEN_GET_REQUESTS:
                    bucket["repeat_get_attempts"] = bucket.get("repeat_get_attempts", 0) + 1
                elif len(_SEEN_GET_REQUESTS) < _MAX_TRACKED_GET_REQUESTS:
                    _SEEN_GET_REQUESTS.add(fingerprint)
                else:
                    bucket["repeat_get_tracking_capped"] = True
    try:
        response = (opener or urllib.request.urlopen)(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        _record_core_reset(request, credential, error.code, error.headers)
        if tracked:
            _count_api_response(key, error.code, error.headers)
        raise
    with response as opened:
        status = getattr(opened, "status", None)
        response_url = opened.geturl() if hasattr(opened, "geturl") else request.full_url
        origin = urllib.parse.urlsplit(response_url)
        # Signed artifact storage redirects do not report GitHub API quota.
        quota_headers = (
            getattr(opened, "headers", None) if (origin.scheme, origin.netloc) == ("https", "api.github.com") else None
        )
        _record_core_reset(request, credential, status, quota_headers)
        _record_core_reserve_sample(credential, status, quota_headers)
        if tracked:
            _count_api_response(key, status, quota_headers)
        yield opened


def workflow_pr_input(number: int) -> str:
    """Encode a positive PR number as a GitHub workflow-dispatch input."""
    if type(number) is not int or number <= 0:
        raise ValueError("workflow dispatch pr_number must be a positive integer before encoding")
    return str(number)


def _validate_workflow_dispatch_pr_input(url: str, method: str, data: bytes | None) -> None:
    origin = urllib.parse.urlsplit(url)
    if (
        method.upper() != "POST"
        or (origin.scheme, origin.netloc) != ("https", "api.github.com")
        or not re.fullmatch(r"/repos/[^/]+/[^/]+/actions/workflows/[^/]+/dispatches", origin.path)
        or data is None
    ):
        return
    try:
        payload = json.loads(data)
    except (UnicodeError, ValueError) as exc:
        raise ValueError("workflow dispatch body is not valid JSON") from exc
    inputs = payload.get("inputs") if isinstance(payload, dict) else None
    if isinstance(inputs, dict) and "pr_number" in inputs:
        value = inputs["pr_number"]
        if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
            raise ValueError("workflow dispatch pr_number must be a canonical positive decimal string")


def rest_json(
    *,
    url: str,
    method: str,
    headers: Mapping[str, str],
    data: bytes | None,
    token: str,
    core_reserve: int = 0,
) -> Any:
    """Perform one REST request and return the decoded JSON payload."""
    _validate_workflow_dispatch_pr_input(url, method, data)
    if type(core_reserve) is not int or core_reserve < 0 or (core_reserve and method != "GET"):
        raise ValueError("core_reserve must be nonnegative and may only be set for optional GETs")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            **_REST_HEADERS,
            "Authorization": f"Bearer {token}",
            **headers,
        },
    )
    with _observed_urlopen(request, core_reserve=core_reserve) as response:
        raw_body = response.read().decode("utf-8")
        if not raw_body:
            return None
        return json.loads(raw_body)


def request_rest_json(
    *,
    url: str,
    method: str,
    headers: Mapping[str, str],
    data: bytes | None,
    token: str,
    what: str,
    policy: RetryPolicy = DEFAULT_RETRY_POLICY,
    sleeper: Callable[[float], None] = time.sleep,
    core_reserve: int = 0,
) -> Any:
    """REST request with the shared bounded-retry boundary."""
    # A missing response does not prove that the reviewer was not assigned.
    # This mutation has no delivery idempotency key and must not be replayed.
    if method.upper() == "POST" and re.fullmatch(
        r"/repos/[^/]+/[^/]+/pulls/[1-9][0-9]*/requested_reviewers", urllib.parse.urlsplit(url).path
    ):
        policy = RetryPolicy(attempts=1)
    return execute_with_retry(
        lambda: rest_json(url=url, method=method, headers=headers, data=data, token=token, core_reserve=core_reserve),
        what=what,
        policy=policy,
        sleeper=sleeper,
    )


def graphql_json(
    *,
    url: str,
    headers: Mapping[str, str],
    query: str,
    variables: dict[str, Any],
    token: str,
) -> Any:
    """Perform one GraphQL request, failing closed on query errors."""
    request = urllib.request.Request(
        url,
        data=json.dumps({"query": query, "variables": variables}).encode("utf-8"),
        method="POST",
        headers={
            **_REST_HEADERS,
            "Authorization": f"Bearer {token}",
            **headers,
        },
    )
    with _observed_urlopen(request) as response:
        payload = json.loads(response.read().decode("utf-8"))
    errors = payload.get("errors")
    if errors:
        text = str(errors)
        if any(pattern.search(text) for pattern in NODE_RESOLUTION_404_PATTERNS):
            raise GitHubRequestError(f"GraphQL node-resolution error: {text[:200]}", category="node-resolution")
        raise RuntimeError(f"GraphQL query failed: {errors}")
    return payload["data"]


def request_graphql_json(
    *,
    url: str,
    headers: Mapping[str, str],
    query: str,
    variables: dict[str, Any],
    token: str,
    what: str,
    policy: RetryPolicy = DEFAULT_RETRY_POLICY,
    sleeper: Callable[[float], None] = time.sleep,
) -> Any:
    """GraphQL request with the shared bounded-retry boundary."""
    return execute_with_retry(
        lambda: graphql_json(url=url, headers=headers, query=query, variables=variables, token=token),
        what=what,
        policy=policy,
        sleeper=sleeper,
    )


class _ReconcileArtifactRedirect(urllib.request.HTTPRedirectHandler):
    """Observe GitHub's authenticated redirect before accessing signed storage."""

    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> urllib.request.Request | None:
        if _reconcile_job_request(req):
            _record_core_reset(req, _core_credential(req), code, headers)
            if _read_reconcile_core_reset(req):
                _count_budget_deferral(req, "confirmed_core_exhaustion")
                raise GitHubUnavailable(
                    "GitHub REST core bucket",
                    attempts=1,
                    last=GitHubRequestError(
                        "confirmed job quota exhausted at GitHub artifact redirect",
                        category="transient",
                        quota_exhausted=True,
                    ),
                )
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise GitHubRequestError("artifact redirect must use HTTPS", category="permanent")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def rest_bytes(
    *,
    url: str,
    method: str,
    headers: Mapping[str, str],
    token: str,
) -> bytes:
    """Perform one REST request and return the raw response body bytes.

    Used for authenticated binary downloads (e.g. Actions artifact archives)
    that cannot be decoded as JSON. The shared bounded-retry boundary still
    applies, so a transient failure is retried and exhaustion raises the typed
    :class:`GitHubUnavailable` outcome.
    """
    request = urllib.request.Request(
        url,
        method=method,
        headers={
            **_REST_HEADERS,
            **{name: value for name, value in headers.items() if name.lower() != "authorization"},
        },
    )
    # Authenticate the API request without forwarding its credential to signed storage redirects.
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    opener = None
    if _reconcile_job_request(request) and re.fullmatch(
        r"/repos/[^/]+/[^/]+/actions/artifacts/[1-9][0-9]*/zip", urllib.parse.urlsplit(url).path
    ):
        opener = urllib.request.build_opener(_ReconcileArtifactRedirect()).open
    opened = _observed_urlopen(request) if opener is None else _observed_urlopen(request, opener=opener)
    with opened as response:
        return response.read()


def request_rest_bytes(
    *,
    url: str,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    token: str,
    what: str,
    policy: RetryPolicy = DEFAULT_RETRY_POLICY,
    sleeper: Callable[[float], None] = time.sleep,
) -> bytes:
    """Raw-bytes REST request with the shared bounded-retry boundary."""
    return execute_with_retry(
        lambda: rest_bytes(url=url, method=method, headers=headers or {}, token=token),
        what=what,
        policy=policy,
        sleeper=sleeper,
    )


def _reconcile_read_cli(endpoint: str) -> int:
    """One same-repository GET for the existing serialized Reconcile shell."""
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not token:
        return 2
    prefix = f"repos/{repository}/"
    path = urllib.parse.urlsplit(endpoint)
    if (
        path.scheme
        or path.netloc
        or path.fragment
        or not path.path.startswith(prefix)
        or any(part in {"", ".", ".."} for part in urllib.parse.unquote(path.path).split("/"))
        or any(ord(char) < 33 for char in endpoint)
    ):
        return 2
    url = f"https://api.github.com/{endpoint}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    if not _reconcile_job_request(request):
        return 2
    try:
        data = request_rest_bytes(url=url, token=token, what="Reconcile repository GET", policy=RetryPolicy(attempts=1))
        if _read_reconcile_core_reset(request):
            return 1
        sys.stdout.buffer.write(data)
    except (GitHubUnavailable, GitHubRequestError, RequestDeadlineExceeded, OSError):
        # The transport logs bounded counters; never print provider payloads or credentials.
        return 1
    return 0


def _reconcile_receipt_cli(head: str, context: str) -> int:
    """Write only the existing resolution receipt, without replaying a mutation."""
    if not re.fullmatch(r"[a-f0-9]{40}", head) or not re.fullmatch(
        r"hunter-resolution-reconcile/[1-9][0-9]*/[1-9][0-9]*", context
    ):
        return 2
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    url = f"https://api.github.com/repos/{repo}/statuses/{head}"
    if not _reconcile_job_request(urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})):
        return 2
    payload = {"state": "success", "context": context, "description": "Resolution wake-up consumed at this exact HEAD"}
    try:
        request_rest_json(
            url=url,
            method="POST",
            headers={"Content-Type": "application/json"},
            data=json.dumps(payload).encode(),
            token=token,
            what="Reconcile resolution receipt",
            policy=RetryPolicy(attempts=1),
        )
    except (GitHubRequestError, RequestDeadlineExceeded, OSError, ValueError):
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--reconcile-receipt":
        raise SystemExit(_reconcile_receipt_cli(sys.argv[2], sys.argv[3]))
    if len(sys.argv) != 3 or sys.argv[1] != "--reconcile-read":
        raise SystemExit(2)
    raise SystemExit(_reconcile_read_cli(sys.argv[2]))
