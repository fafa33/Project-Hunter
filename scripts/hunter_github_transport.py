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
- ``Retry-After`` is honored when present, capped at the policy's maximum
  delay so CI runs stay bounded.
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


def parse_retry_after(headers: Mapping[str, str] | None) -> float | None:
    """Parse ``Retry-After`` seconds from response headers, if present."""
    value = (headers or {}).get("Retry-After")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        # HTTP-date form has no seconds semantics for our deterministic
        # backoff; callers fall back to the policy delay.
        return None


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

    A server-provided ``Retry-After`` exceeding ``MAX_SERVER_COOLDOWN_SECONDS``
    (e.g. GitHub's 3600s rate-limit reset) is treated as permanent exhaustion:
    the request fails immediately without retrying, because CI runs cannot
    wait for an hour-long cooldown.
    """
    last_error: GitHubRequestError | None = None
    for attempt in range(1, policy.attempts + 1):
        try:
            bounded_timeout(_REQUEST_TIMEOUT_SECONDS)
            result = fn()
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
        # Rate-limit exhaustion (403/429 with rate-limit patterns) with a server cooldown
        # exceeding MAX_SERVER_COOLDOWN_SECONDS (e.g. 3600s) is treated as permanent
        # exhaustion: CI runs cannot wait for an hour-long reset. Other transient errors
        # (503, 502, etc.) still respect Retry-After but cap at policy max delay.
        is_rate_limit = (
            last_error.status_code in {403, 429}
            and last_error.category == "transient"
            and last_error.retry_after is not None
            and last_error.retry_after > MAX_SERVER_COOLDOWN_SECONDS
        )
        if last_error.quota_exhausted or is_rate_limit:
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
            delay = min(delay, policy.max_delay_seconds)
            print(
                f"... {what} failed ({last_error.category}): {last_error}; "
                f"retrying in {delay:.1f}s (attempt {attempt}/{policy.attempts})"
            )
            sleeper(bounded_timeout(delay))

    assert last_error is not None
    raise GitHubUnavailable(what, attempts=policy.attempts, last=last_error)


_USAGE: dict[str, dict[str, Any]] = {}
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


def _count_api_response(operation: str, status: object, headers: Mapping[str, str] | None) -> None:
    with _USAGE_LOCK:
        bucket = _USAGE[operation]
        bucket["responses"] += 1
        if type(status) is int and 100 <= status <= 599:
            codes = bucket["http_statuses"]
            codes[str(status)] = codes.get(str(status), 0) + 1
        if headers:
            resource = headers.get("X-RateLimit-Resource")
            if resource in _BUCKET_NAMES:
                sample: dict[str, Any] = {"resource": resource}
                for key in ("limit", "remaining", "used", "reset"):
                    value = headers.get(f"X-RateLimit-{key.title()}", "")
                    if isinstance(value, str) and len(value) <= 16 and value.isascii() and value.isdecimal():
                        sample[key] = int(value)
                bucket["quota"] = sample


def emit_api_usage_summary() -> None:
    """Emit measured transport traffic as job diagnostics, not canonical proof."""
    with _USAGE_LOCK:
        if not _USAGE:
            return
        rows = [{"operation": operation, **row} for operation, row in sorted(_USAGE.items())]
        _USAGE.clear()
        _SEEN_GET_REQUESTS.clear()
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
_CORE_RESET_BY_CREDENTIAL: dict[bytes, int] = {}
_CORE_RESET_LOCK = threading.Lock()
_MAX_TRACKED_CORE_CREDENTIALS = 64


def _core_credential(request: urllib.request.Request) -> bytes | None:
    url = urllib.parse.urlsplit(request.full_url)
    if url.scheme != "https" or url.netloc != "api.github.com":
        return None
    if request.get_method() not in {"GET", "POST"} or _CORE_REPO_QUOTA_PATH.fullmatch(url.path) is None:
        return None
    auth = request.get_header("Authorization", "")
    if not isinstance(auth, str) or not auth.startswith("Bearer ") or not auth[7:]:
        return None
    return hashlib.sha256(auth.encode("utf-8")).digest()


def _confirmed_core_reset(error: urllib.error.HTTPError) -> int | None:
    headers = error.headers
    if (
        error.code not in {403, 429}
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
    marker = os.environ.get("HUNTER_RECONCILE_CORE_RESET_FILE", "")
    runner_temp = os.environ.get("RUNNER_TEMP", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or not marker
        or not runner_temp
        or not repository
        or not token
        or not os.path.isabs(marker)
        or os.path.realpath(os.path.dirname(marker)) != os.path.realpath(runner_temp)
        or not urllib.parse.urlsplit(request.full_url).path.startswith(f"/repos/{repository}/")
        or not hmac.compare_digest(request.get_header("Authorization", "").encode(), f"Bearer {token}".encode())
    ):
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


@contextmanager
def _observed_urlopen(request: urllib.request.Request) -> Iterator[Any]:
    credential = _core_credential(request)
    if credential is not None:
        with _CORE_RESET_LOCK:
            now = time.time()
            for key, until in tuple(_CORE_RESET_BY_CREDENTIAL.items()):
                if until <= now:
                    del _CORE_RESET_BY_CREDENTIAL[key]
            if credential in _CORE_RESET_BY_CREDENTIAL:
                raise GitHubUnavailable(
                    "GitHub REST core bucket",
                    attempts=0,
                    last=GitHubRequestError(
                        "confirmed quota exhausted until provider reset",
                        category="transient",
                        quota_exhausted=True,
                    ),
                )
    tracked = os.environ.get("GITHUB_ACTIONS") == "true"
    operation = _api_operation(request) if tracked else ""
    if tracked:
        with _USAGE_LOCK:
            bucket = _USAGE.setdefault(operation, {"attempts": 0, "responses": 0, "http_statuses": {}})
            bucket["attempts"] += 1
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
        response = urllib.request.urlopen(request, timeout=bounded_timeout(_REQUEST_TIMEOUT_SECONDS))
    except urllib.error.HTTPError as error:
        if credential is not None and (reset := _confirmed_core_reset(error)) is not None:
            with _CORE_RESET_LOCK:
                if (
                    credential in _CORE_RESET_BY_CREDENTIAL
                    or len(_CORE_RESET_BY_CREDENTIAL) < _MAX_TRACKED_CORE_CREDENTIALS
                ):
                    _CORE_RESET_BY_CREDENTIAL[credential] = max(reset, _CORE_RESET_BY_CREDENTIAL.get(credential, 0))
            _report_reconcile_core_reset(request, reset)
        if tracked:
            _count_api_response(operation, error.code, error.headers)
        raise
    with response as opened:
        if tracked:
            _count_api_response(operation, getattr(opened, "status", None), getattr(opened, "headers", None))
        yield opened


def rest_json(
    *,
    url: str,
    method: str,
    headers: Mapping[str, str],
    data: bytes | None,
    token: str,
) -> Any:
    """Perform one REST request and return the decoded JSON payload."""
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
    with _observed_urlopen(request) as response:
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
) -> Any:
    """REST request with the shared bounded-retry boundary."""
    return execute_with_retry(
        lambda: rest_json(url=url, method=method, headers=headers, data=data, token=token),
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
    with _observed_urlopen(request) as response:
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
