"""Regression tests for the shared Hunter GitHub transport resilience boundary.

Proofs covered (mission A/B requirements):

- transient HTTP failures (429/500/502/503/504) are retried with bounded
  deterministic backoff and recover when GitHub recovers;
- repeated transient failures exhaust after exactly the policy's attempt
  bound and raise the typed ``GitHubUnavailable`` fail-closed outcome;
- ``Retry-After`` is honored without shortening; long cooldowns defer
  immediately so CI stays bounded;
- node-resolution 404s are infrastructure failures: retried like transient
  errors, never treated as "not found";
- ordinary 404s (and every other permanent status) are never retried;
- transport errors (URLError) and malformed JSON are transient;
- ``gh`` CLI failure diagnostics are classified the same way;
- backoff delays are deterministic (no jitter, CI-safe).
"""

import io
import json
import urllib.error
import urllib.request
from email.message import Message

import hunter_github_transport as transport
import pytest


def _http_error(status: int, body: str, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://api.github.com/test",
        status,
        "failure",
        headers or {},
        io.BytesIO(body.encode("utf-8")),
    )


@pytest.mark.parametrize("value", [848, True, 848.0, None, "0848", "848.0", "８４８", "0"])
def test_workflow_dispatch_rejects_noncanonical_pr_wire_type_before_network(monkeypatch, value):
    attempts = []

    def unexpected_wire(request, **_kwargs):
        attempts.append(request)
        return io.BytesIO(b"")

    monkeypatch.setattr(transport, "_observed_urlopen", unexpected_wire)
    with pytest.raises(ValueError, match="pr_number.*decimal string"):
        transport.request_rest_json(
            url="https://api.github.com/repos/fafa33/Project-Hunter/actions/workflows/330418876/dispatches",
            method="POST",
            headers={},
            data=json.dumps({"ref": "main", "inputs": {"pr_number": value}}).encode(),
            token="fixture",
            what="scoped Readiness",
        )
    assert attempts == []


def test_workflow_dispatch_preserves_required_number_as_decimal_json_string(monkeypatch):
    attempted = []

    def capture_wire(request, **_kwargs):
        attempted.append(json.loads(request.data))
        return io.BytesIO(b"")

    monkeypatch.setattr(transport, "_observed_urlopen", capture_wire)
    transport.request_rest_json(
        url="https://api.github.com/repos/fafa33/Project-Hunter/actions/workflows/hunter-merge-readiness.yml/dispatches",
        method="POST",
        headers={},
        data=json.dumps({"ref": "main", "inputs": {"pr_number": transport.workflow_pr_input(848)}}).encode(),
        token="fixture",
        what="scoped Readiness",
    )
    assert attempted == [{"ref": "main", "inputs": {"pr_number": "848"}}]


class TestClassification:
    def test_http_503_classified_transient(self):
        exc = transport.classify_http_error(_http_error(503, "No server is currently available to process the request"))
        assert exc.category == "transient"
        assert exc.status_code == 503
        assert exc.retryable

    @pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
    def test_all_transient_statuses_retryable(self, code):
        exc = transport.classify_http_error(_http_error(code, "boom"))
        assert exc.category == "transient"
        assert exc.retryable

    def test_node_resolution_404_is_retryable_infrastructure_failure(self):
        exc = transport.classify_http_error(
            _http_error(404, "Could not resolve to a node with the global id of 'PR_kwDOTRDHr87_tH6X'")
        )
        assert exc.category == "node-resolution"
        assert exc.status_code == 404
        assert exc.retryable

    def test_ordinary_404_is_permanent_and_never_retried(self):
        exc = transport.classify_http_error(_http_error(404, "Not Found"))
        assert exc.category == "permanent"
        assert not exc.retryable

    def test_rate_limit_403_is_transient(self):
        exc = transport.classify_http_error(_http_error(403, "API rate limit exceeded for installation"))
        assert exc.category == "transient"
        assert exc.retryable

    def test_permission_403_remains_permanent(self):
        exc = transport.classify_http_error(_http_error(403, "Resource not accessible by integration"))
        assert exc.category == "permanent"
        assert not exc.retryable

    def test_retry_after_parsed_from_headers(self):
        exc = transport.classify_http_error(_http_error(503, "busy", {"Retry-After": "7"}))
        assert exc.retry_after == 7.0

    def test_retry_after_http_date_honors_server_clock(self, monkeypatch):
        monkeypatch.setattr(transport.time, "time", lambda: 1_800_000_100)
        exc = transport.classify_http_error(
            _http_error(
                503,
                "busy",
                {
                    "Date": "Fri, 15 Jan 2027 08:00:00 GMT",
                    "Retry-After": "Fri, 15 Jan 2027 08:00:07 GMT",
                },
            )
        )
        assert exc.retry_after == 7.0

    def test_cli_failure_transient_http_classified(self):
        exc = transport.classify_cli_failure("gh api failed: HTTP 503\nNo server is currently available")
        assert exc.category == "transient"
        assert exc.status_code == 503
        assert exc.retryable

    def test_cli_rate_limit_403_is_transient(self):
        exc = transport.classify_cli_failure("gh: API rate limit exceeded for installation (HTTP 403)")
        assert exc.category == "transient"
        assert exc.retryable

    def test_cli_failure_node_resolution_404_classified(self):
        exc = transport.classify_cli_failure(
            "HTTP 404\nCould not resolve to a node with the global id of 'PR_kwDOTRDHr87_tH6X'"
        )
        assert exc.category == "node-resolution"
        assert exc.retryable

    def test_cli_failure_plain_404_permanent(self):
        exc = transport.classify_cli_failure("HTTP 404: Not Found")
        assert exc.category == "permanent"
        assert not exc.retryable

    def test_cli_failure_git_command_permanent(self):
        exc = transport.classify_cli_failure("fatal: not a git repository")
        assert exc.category == "permanent"
        assert not exc.retryable

    def test_urlerror_classified_transport(self):
        exc = transport.classify_transport_error(urllib.error.URLError("connection refused"))
        assert exc.category == "transport"
        assert exc.retryable

    def test_retry_policy_delays_deterministic(self):
        policy = transport.RetryPolicy(attempts=5, base_delay_seconds=1.0, max_delay_seconds=8.0)
        assert [policy.delay_seconds(a) for a in (1, 2, 3, 4, 5)] == [1.0, 2.0, 4.0, 8.0, 8.0]


class TestExecuteWithRetry:
    def test_transient_then_success_recovers_with_bounded_retries(self):
        calls = []
        sleeps = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise _http_error(503, "no server available")
            return "ok"

        result = transport.execute_with_retry(flaky, what="probe", sleeper=sleeps.append)
        assert result == "ok"
        assert len(calls) == 3
        assert sleeps == [1.0, 2.0]

    def test_repeated_transient_exhausts_bounded_and_raises_typed_unavailable(self):
        calls = []
        sleeps = []

        def always_broken():
            calls.append(1)
            raise _http_error(503, "no server available")

        with pytest.raises(transport.GitHubUnavailable) as raised:
            transport.execute_with_retry(always_broken, what="probe", sleeper=sleeps.append)
        assert raised.value.attempts == 3
        assert len(calls) == 3
        assert sleeps == [1.0, 2.0]
        assert "probe" in str(raised.value)

    def test_retry_after_outside_policy_defers_without_shortening(self):
        calls = []
        sleeps = []

        def slow_recovery():
            calls.append(1)
            raise _http_error(503, "busy", {"Retry-After": "999"})

        with pytest.raises(transport.GitHubUnavailable):
            transport.execute_with_retry(
                slow_recovery, what="probe", sleeper=sleeps.append, policy=transport.RetryPolicy(attempts=2)
            )
        assert calls == [1]
        assert sleeps == []

    def test_retry_after_seconds_used_when_within_bound(self):
        sleeps = []

        def slow_recovery():
            raise _http_error(503, "busy", {"Retry-After": "3"})

        with pytest.raises(transport.GitHubUnavailable):
            transport.execute_with_retry(
                slow_recovery, what="probe", sleeper=sleeps.append, policy=transport.RetryPolicy(attempts=2)
            )
        assert sleeps == [3.0]

    def test_node_resolution_404_recovers_then_succeeds(self):
        calls = []
        sleeps = []

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise _http_error(404, "Could not resolve to a node with the global id of 'PR_x'")
            return "data"

        assert transport.execute_with_retry(flaky, what="reviews", sleeper=sleeps.append) == "data"
        assert sleeps == [1.0]

    def test_node_resolution_404_exhaustion_is_typed_unavailable(self):
        def always_broken():
            raise _http_error(404, "Could not resolve to a node with the global id of 'PR_x'")

        with pytest.raises(transport.GitHubUnavailable) as raised:
            transport.execute_with_retry(always_broken, what="reviews", sleeper=lambda _: None)
        assert raised.value.attempts == 3
        assert "node-resolution" in str(raised.value.last.category)

    def test_permanent_404_never_retried(self):
        sleeps = []

        def not_found():
            raise _http_error(404, "Not Found")

        with pytest.raises(transport.GitHubRequestError) as raised:
            transport.execute_with_retry(not_found, what="probe", sleeper=sleeps.append)
        assert raised.value.category == "permanent"
        assert sleeps == []

    def test_urlerror_transient_then_exhausts(self):
        def broken():
            raise urllib.error.URLError("connection reset")

        with pytest.raises(transport.GitHubUnavailable) as raised:
            transport.execute_with_retry(broken, what="probe", sleeper=lambda _: None)
        assert raised.value.attempts == 3

    def test_malformed_json_retried_then_typed(self):
        def broken():
            raise json.JSONDecodeError("boom", "doc", 0)

        with pytest.raises(transport.GitHubUnavailable):
            transport.execute_with_retry(broken, what="probe", sleeper=lambda _: None)

    def test_typed_retryable_error_retried(self):
        calls = []
        sleeps = []

        def flaky():
            calls.append(1)
            if len(calls) < 2:
                raise transport.GitHubRequestError("transient", category="transient", status_code=500)
            return "ok"

        assert transport.execute_with_retry(flaky, what="probe", sleeper=sleeps.append) == "ok"
        assert sleeps == [1.0]

    def test_typed_permanent_error_not_retried(self):
        sleeps = []

        def broken():
            raise transport.GitHubRequestError("permanent", category="permanent", status_code=400)

        with pytest.raises(transport.GitHubRequestError):
            transport.execute_with_retry(broken, what="probe", sleeper=sleeps.append)
        assert sleeps == []

    def test_single_attempt_policy_never_sleeps(self):
        sleeps = []

        def broken():
            raise _http_error(503, "busy")

        with pytest.raises(transport.GitHubUnavailable) as raised:
            transport.execute_with_retry(
                broken, what="probe", sleeper=sleeps.append, policy=transport.RetryPolicy(attempts=1)
            )
        assert raised.value.attempts == 1
        assert sleeps == []

    def test_rate_limit_exhaustion_stops_immediately_but_is_typed_unavailable(self):
        """A 403/429 with Retry-After beyond the CI bound stops at once, yet stays typed.

        Regression (Codex Finding B, PR #795): the early-termination path raised a
        permanent ``GitHubRequestError`` instead of ``GitHubUnavailable``, so callers
        that key their infrastructure-outage handling on ``GitHubUnavailable`` fell
        through to a generic invalid-evidence path and issued *more* requests against
        the exhausted API. The typed outcome must preserve the actual attempt count
        and the original classified (transient) error, with no further sleeping.
        """
        sleeps = []
        calls = {"n": 0}

        def exhausted():
            calls["n"] += 1
            raise _http_error(429, "slow down", {"Retry-After": str(int(transport.MAX_SERVER_COOLDOWN_SECONDS) + 60)})

        with pytest.raises(transport.GitHubUnavailable) as raised:
            transport.execute_with_retry(exhausted, what="probe", sleeper=sleeps.append)

        error = raised.value
        assert error.attempts == 1, "must stop after the first exhaustion, not the full policy bound"
        assert calls["n"] == 1, "no additional API lookup through the incorrect exception path"
        assert sleeps == [], "an hour-long cooldown must never be slept"
        assert isinstance(error.last, transport.GitHubRequestError)
        assert error.last.category == "transient", "the original classified error is preserved"
        assert error.last.status_code == 429
        assert error.category == "unavailable"


def test_artifact_redirect_keeps_credential_only_on_initial_request(monkeypatch):
    from contextlib import contextmanager

    @contextmanager
    def observe(request):
        assert request.get_header("Authorization") == "Bearer fixture-not-a-secret"
        redirected = urllib.request.HTTPRedirectHandler().redirect_request(
            request, None, 302, "Found", {}, "https://download.example.invalid/fixture.zip"
        )
        assert redirected is not None
        assert redirected.get_header("Authorization") is None
        yield io.BytesIO(b"fixture")

    monkeypatch.setattr(transport, "_observed_urlopen", observe)
    assert (
        transport.rest_bytes(
            url="https://api.github.com/repos/example/project/actions/artifacts/1/zip",
            method="GET",
            headers={"authorization": "Bearer ignored-fixture"},
            token="fixture-not-a-secret",
        )
        == b"fixture"
    )


def test_same_verified_core_bucket_stops_without_blocking_independent_credential(monkeypatch):
    clock = [1000.0]
    net = []
    monkeypatch.setattr(transport.time, "time", lambda: clock[0])

    def open_request(request, *, timeout):
        credential = request.get_header("Authorization")
        net.append((credential, request.full_url))
        if len(net) == 1:
            headers = Message()
            headers["X-RateLimit-Remaining"] = "0"
            headers["X-RateLimit-Reset"] = "1060"
            headers["X-RateLimit-Resource"] = "core"
            raise urllib.error.HTTPError(
                request.full_url,
                403,
                "quota",
                headers,
                io.BytesIO(b'{"message":"API rate limit exceeded for installation."}'),
            )
        return io.BytesIO(b"{}")

    monkeypatch.setattr(transport.urllib.request, "urlopen", open_request)

    def read(pr, credential):
        return transport.request_rest_json(
            url=f"https://api.github.com/repos/example/project/pulls/{pr}",
            method="GET",
            headers={},
            data=None,
            token=credential,
            what="fixture",
        )

    with pytest.raises(transport.GitHubUnavailable, match="after 1 attempts"):
        read(100, "fixture-a")
    with pytest.raises(transport.GitHubUnavailable) as stop:
        read(101, "fixture-a")
    assert len(net) == 1, net
    assert stop.value.last.quota_exhausted
    assert read(102, "fixture-b") == {}
    clock[0] = 1060.0
    assert read(103, "fixture-a") == {}
    assert len(net) == 3


def test_permission_error_or_wrong_bucket_cannot_suppress_another_request(monkeypatch):
    net = []
    monkeypatch.setattr(transport.time, "time", lambda: 1000.0)

    def open_request(request, *, timeout):
        net.append(request.full_url)
        if len(net) <= 2:
            headers = Message()
            headers["X-RateLimit-Reset"] = "1060"
            headers["X-RateLimit-Remaining"] = "0" if len(net) == 2 else "20"
            headers["X-RateLimit-Resource"] = "search" if len(net) == 2 else "core"
            body = (
                b'{"message":"API rate limit exceeded for installation."}'
                if len(net) == 2
                else b'{"message":"Resource not accessible."}'
            )
            raise urllib.error.HTTPError(request.full_url, 403, "fixture", headers, io.BytesIO(body))
        return io.BytesIO(b"{}")

    monkeypatch.setattr(transport.urllib.request, "urlopen", open_request)

    def read(pr):
        return transport.request_rest_json(
            url=f"https://api.github.com/repos/example/project/pulls/{pr}",
            method="GET",
            headers={},
            data=None,
            token="fixture-permission-case",
            what="fixture",
        )

    with pytest.raises(transport.GitHubRequestError, match="Resource not accessible"):
        read(200)
    with pytest.raises(transport.GitHubUnavailable, match="after 1 attempts"):
        read(201)
    assert read(202) == {}
    assert len(net) == 3


@pytest.mark.parametrize(
    ("token", "repo", "resource", "remaining", "expected"),
    [
        ("fixture-job", "example/project", "core", "0", "1060\n"),
        ("fixture-job", "example/other", "core", "0", ""),
        ("fixture-other", "example/project", "core", "0", ""),
        ("fixture-job", "example/project", "search", "0", ""),
        ("fixture-job", "example/project", "core", "12", ""),
    ],
)
def test_reconcile_exports_confirmed_quota_only_for_its_job(
    monkeypatch, tmp_path, token, repo, resource, remaining, expected
):
    marker = tmp_path / "quota"
    marker.touch(mode=0o600)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-job")
    monkeypatch.setenv("HUNTER_RECONCILE_CORE_RESET_FILE", str(marker))
    monkeypatch.setattr(transport.time, "time", lambda: 1000.0)
    monkeypatch.setattr(transport, "_CORE_RESET_BY_CREDENTIAL", {})

    def deny(request, *, timeout):
        raise _http_error(
            403,
            '{"message":"API rate limit exceeded for installation."}',
            {"X-RateLimit-Reset": "1060", "X-RateLimit-Resource": resource, "X-RateLimit-Remaining": remaining},
        )

    monkeypatch.setattr(transport.urllib.request, "urlopen", deny)
    with pytest.raises(transport.GitHubUnavailable):
        transport.request_rest_json(
            url=f"https://api.github.com/repos/{repo}/pulls/100",
            method="GET",
            headers={},
            data=None,
            token=token,
            what="fixture",
        )
    assert marker.read_text() == expected


@pytest.mark.parametrize(
    ("token", "repo", "resource", "remaining", "expected"),
    [
        ("fixture-job", "example/project", "core", "0", "1060\n"),
        ("fixture-job", "example/other", "core", "0", ""),
        ("fixture-other", "example/project", "core", "0", ""),
        ("fixture-job", "example/project", "search", "0", ""),
        ("fixture-job", "example/project", "core", "12", ""),
    ],
)
@pytest.mark.parametrize(
    ("method", "path", "recognized"),
    [
        ("GET", "commits/" + "a" * 40 + "/statuses", True),
        ("GET", "issues/42/comments?per_page=100&page=2", True),
        ("GET", "pulls/42/comments?per_page=100", True),
        ("GET", "pulls/42/reviews/55/comments?per_page=100", True),
        ("POST", "issues/42/comments", False),
        ("POST", "pulls/42/comments/55/replies", False),
        ("GET", "issues/42/comments/55", False),
    ],
)
def test_review_reads_export_confirmed_quota_only_for_their_job(
    monkeypatch, tmp_path, token, repo, resource, remaining, expected, method, path, recognized
):
    marker = tmp_path / "quota"
    marker.touch(mode=0o600)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-job")
    monkeypatch.setenv("HUNTER_RECONCILE_CORE_RESET_FILE", str(marker))
    monkeypatch.setattr(transport.time, "time", lambda: 1000.0)
    monkeypatch.setattr(transport, "_CORE_RESET_BY_CREDENTIAL", {})

    def deny(request, *, timeout):
        raise _http_error(
            403,
            '{"message":"API rate limit exceeded for installation."}',
            {"X-RateLimit-Reset": "1060", "X-RateLimit-Resource": resource, "X-RateLimit-Remaining": remaining},
        )

    monkeypatch.setattr(transport.urllib.request, "urlopen", deny)
    with pytest.raises(transport.GitHubUnavailable):
        transport.request_rest_json(
            url=f"https://api.github.com/repos/{repo}/{path}",
            method=method,
            headers={},
            data=None,
            token=token,
            what="fixture",
        )
    assert marker.read_text() == (expected if recognized else "")


def test_usage_summary_counts_exact_repeat_reads_without_disclosing_request(monkeypatch, capsys):
    import json

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(transport, "_USAGE", {})
    headers = Message()
    headers["X-RateLimit-Resource"] = "core"
    headers["X-RateLimit-Limit"] = "5000"

    def opened(request, *, timeout):
        response = io.BytesIO(b"{}")
        response.headers = headers
        response.status = 200
        return response

    monkeypatch.setattr(transport.urllib.request, "urlopen", opened)
    base = "https://api.github.com/repos/example/project/pulls/321"
    for suffix, token in (
        ("?page=1", "fixture-credential-a"),
        ("?page=1", "fixture-credential-a"),
        ("?page=2", "fixture-credential-a"),
        ("?page=1", "fixture-credential-b"),
    ):
        transport.rest_json(url=base + suffix, method="GET", headers={}, data=None, token=token)
    transport.emit_api_usage_summary()
    output = capsys.readouterr().err
    rows = json.loads(output.split("[Hunter GitHub API usage] ", 1)[1])["operations"]
    assert sorted(row["attempts"] for row in rows) == [1, 3]
    assert len({row["credential"] for row in rows}) == 2
    assert sum(row.get("repeat_get_attempts", 0) for row in rows) == 1
    assert all(row["quota_by_resource"]["core"]["limit"] == 5000 for row in rows)
    assert base not in output and "fixture-credential" not in output and "page=" not in output


def test_usage_separates_bucket_samples_and_counts_wire_retries(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(transport, "_USAGE", {})
    results = iter([_http_error(503, "busy"), ("core", "487"), ("search", "12")])

    def open_mock(_request, *, timeout):
        result = next(results)
        if isinstance(result, BaseException):
            raise result
        resource, remaining = result
        response = io.BytesIO(b"{}")
        response.headers = {"X-RateLimit-Resource": resource, "X-RateLimit-Remaining": remaining}
        response.status = 200
        return response

    monkeypatch.setattr(transport.urllib.request, "urlopen", open_mock)
    for _ in range(2):
        transport.request_rest_json(
            url="https://api.github.com/repos/example/project/pulls",
            method="GET",
            headers={},
            data=None,
            token="test-token",
            what="fixture",
            sleeper=lambda _: None,
        )
    transport.emit_api_usage_summary()
    output = capsys.readouterr().err
    (row,) = json.loads(output.split("[Hunter GitHub API usage] ", 1)[1])["operations"]
    assert row["credential"] == "actions_job_token"
    assert row["retry_attempts"] == 1
    assert row["http_statuses"] == {"200": 2, "503": 1}
    assert row["quota_by_resource"] == {"core": {"remaining": 487}, "search": {"remaining": 12}}
    assert "test-token" not in output


def test_rate_limit_retry_is_never_shorter_than_provider_cooldown():
    calls = []
    sleeps = []

    def exhausted():
        calls.append(1)
        raise _http_error(429, "secondary rate limit", {"Retry-After": "30"})

    with pytest.raises(transport.GitHubUnavailable) as failure:
        transport.execute_with_retry(exhausted, what="fixture", sleeper=sleeps.append)
    assert failure.value.attempts == 1
    assert calls == [1] and sleeps == []


def test_verified_successful_last_core_request_prevents_followup(monkeypatch):
    reset = 1_800_000_060
    monkeypatch.setattr(transport.time, "time", lambda: reset - 60)
    monkeypatch.setattr(transport, "_CORE_RESET_BY_CREDENTIAL", {})
    hits = []

    def opened(_request, *, timeout):
        hits.append(1)
        response = io.BytesIO(b"{}")
        response.status = 200
        response.headers = {
            "X-RateLimit-Resource": "core",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(reset),
        }
        return response

    monkeypatch.setattr(transport.urllib.request, "urlopen", opened)

    def read(token):
        return transport.rest_json(
            url="https://api.github.com/repos/example/project/pulls",
            method="GET",
            headers={},
            data=None,
            token=token,
        )

    assert read("first") == {}
    with pytest.raises(transport.GitHubUnavailable) as failure:
        read("first")
    assert failure.value.attempts == 0
    assert read("independent") == {}
    assert hits == [1, 1]


@pytest.mark.parametrize(
    ("path", "origin"),
    [
        ("/actions/runs/50118951312/jobs?per_page=100&filter=all", "https://api.github.com"),
        ("/actions/runs/50118951312/attempts/1/jobs?per_page=100", "https://api.github.com"),
        ("/actions/runs/50118951312/artifacts", "https://api.github.com"),
        ("/actions/runs/50118951312/jobs", "https://other.invalid"),
    ],
)
def test_trusted_proof_job_reads_respect_confirmed_core_quota(monkeypatch, path, origin):
    monkeypatch.setattr(transport.time, "time", lambda: 1_800_000_000)
    monkeypatch.setattr(transport, "_CORE_RESET_BY_CREDENTIAL", {})
    wire = []

    def opened(request, *, timeout):
        wire.append(request.full_url)
        response = io.BytesIO(b"{}")
        response.status = 200
        response.headers = {
            "X-RateLimit-Resource": "core",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "1800000060",
        }
        return response

    monkeypatch.setattr(transport.urllib.request, "urlopen", opened)

    def get(url, token="fixture-job"):
        return transport.rest_json(url=url, method="GET", headers={}, data=None, token=token)

    assert get("https://api.github.com/repos/example/project/pulls/123") == {}
    target = origin + "/repos/example/project" + path
    if origin == "https://api.github.com" and "/jobs" in path:
        with pytest.raises(transport.GitHubUnavailable) as failure:
            get(target)
        assert failure.value.attempts == 0
        assert len(wire) == 1
        assert get(target, token="independent-job") == {}
    else:
        assert get(target) == {}
        assert len(wire) == 2


def test_trusted_proof_job_exhaustion_defers_same_credential_write_until_reset(monkeypatch):
    reset = 1_800_000_060
    now = [reset - 60]
    monkeypatch.setattr(transport.time, "time", lambda: now[0])
    monkeypatch.setattr(transport, "_CORE_RESET_BY_CREDENTIAL", {})
    wire = []

    def opened(request, *, timeout):
        wire.append(request.get_method())
        response = io.BytesIO(b"{}")
        response.status = 200
        response.headers = {
            "X-RateLimit-Resource": "core",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(reset),
        }
        return response

    monkeypatch.setattr(transport.urllib.request, "urlopen", opened)
    base = "https://api.github.com/repos/example/project/"
    transport.rest_json(
        url=base + "actions/runs/50/attempts/1/jobs",
        method="GET",
        headers={},
        data=None,
        token="fixture",
    )

    def write():
        return transport.rest_json(
            url=base + "statuses/" + "a" * 40,
            method="POST",
            headers={},
            data=b"{}",
            token="fixture",
        )

    with pytest.raises(transport.GitHubUnavailable) as failure:
        write()
    assert failure.value.attempts == 0
    assert wire == ["GET"]
    now[0] = reset
    assert write() == {}
    assert wire == ["GET", "POST"]


def test_optional_rest_read_preserves_observed_core_reserve(monkeypatch):
    reset = 1_800_000_060
    now = [reset - 60]
    monkeypatch.setattr(transport.time, "time", lambda: now[0])
    wire = []

    def opened(request, *, timeout):
        credential = request.get_header("Authorization")
        wire.append(credential)
        response = io.BytesIO(b"{}")
        response.status = 200
        response.headers = {
            "X-RateLimit-Resource": "core",
            "X-RateLimit-Remaining": "3" if credential == "Bearer fixture-reserve" else "40",
            "X-RateLimit-Reset": str(reset if now[0] < reset else reset + 3600),
        }
        return response

    monkeypatch.setattr(transport.urllib.request, "urlopen", opened)

    def read(token, **kwargs):
        return transport.request_rest_json(
            url="https://api.github.com/repos/example/project/pulls/42",
            method="GET",
            headers={},
            data=None,
            token=token,
            what="fixture",
            **kwargs,
        )

    assert read("fixture-reserve") == {}
    with pytest.raises(transport.GitHubUnavailable) as failure:
        read("fixture-reserve", core_reserve=3)
    assert failure.value.attempts == 0
    assert wire == ["Bearer fixture-reserve"]
    assert read("fixture-elsewhere", core_reserve=3) == {}
    assert read("fixture-reserve") == {}
    now[0] = reset
    assert read("fixture-reserve", core_reserve=3) == {}
    assert len(wire) == 4


def test_concurrent_optional_reads_cannot_both_spend_last_unreserved_slot(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    monkeypatch.setattr(transport.time, "time", lambda: 1_800_000_000)
    monkeypatch.setattr(transport, "_CORE_RESERVE_SAMPLE", {})
    entered, finish = Event(), Event()
    paths = []

    def opened(request, *, timeout):
        path = request.full_url.rsplit("/", 1)[-1]
        paths.append(path)
        if path == "42":
            entered.set()
            assert finish.wait(3)
        response = io.BytesIO(b"{}")
        response.status = 200
        response.headers = {
            "X-RateLimit-Resource": "core",
            "X-RateLimit-Remaining": "4" if path == "41" else "3",
            "X-RateLimit-Reset": "1800000060",
        }
        return response

    monkeypatch.setattr(transport.urllib.request, "urlopen", opened)

    def read(pr, reserve):
        return transport.request_rest_json(
            url=f"https://api.github.com/repos/example/project/pulls/{pr}",
            method="GET",
            headers={},
            data=None,
            token="fixture-concurrent",
            what="fixture",
            core_reserve=reserve,
        )

    assert read(41, 0) == {}
    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(read, 42, 3)
        try:
            assert entered.wait(3)
            with pytest.raises(transport.GitHubUnavailable) as failure:
                read(43, 3)
            assert failure.value.attempts == 0
            assert paths == ["41", "42"]
        finally:
            finish.set()
        assert in_flight.result(timeout=3) == {}
    assert read(44, 0) == {}


def test_budget_telemetry_separates_deferred_requests_from_wire_attempts(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-budget")
    monkeypatch.setattr(transport.time, "time", lambda: 1_800_000_000)
    monkeypatch.setattr(transport, "_CORE_RESERVE_SAMPLE", {})
    monkeypatch.setattr(transport, "_CORE_RESET_BY_CREDENTIAL", {})
    monkeypatch.setattr(transport, "_USAGE", {})
    monkeypatch.setattr(transport, "_SEEN_GET_REQUESTS", set())
    counter = 0

    def opened(_request, *, timeout):
        nonlocal counter
        counter += 1
        response = io.BytesIO(b"{}")
        response.status = 200
        response.headers = {
            "X-RateLimit-Resource": "core",
            "X-RateLimit-Remaining": "1" if counter == 1 else "0",
            "X-RateLimit-Reset": "1800000060",
        }
        return response

    monkeypatch.setattr(transport.urllib.request, "urlopen", opened)

    def read(reserve=0):
        return transport.request_rest_json(
            url="https://api.github.com/repos/example/project/pulls/42",
            method="GET",
            headers={},
            data=None,
            token="fixture-budget",
            what="fixture",
            core_reserve=reserve,
        )

    assert read() == {}
    with pytest.raises(transport.GitHubUnavailable):
        read(1)
    assert read() == {}
    with pytest.raises(transport.GitHubUnavailable):
        read()
    transport.emit_api_usage_summary()
    output = capsys.readouterr().err
    (row,) = json.loads(output.split("[Hunter GitHub API usage] ", 1)[1])["operations"]
    assert row["attempts"] == counter == 2
    assert row["budget_deferrals"] == {"confirmed_core_exhaustion": 1, "protected_core_reserve": 1}
    assert row["credential"] == "actions_job_token"
    assert "fixture-budget" not in output


@pytest.mark.parametrize("value", ["-1", "nan", "7.5", "not a date"])
def test_malformed_rate_limit_retry_after_does_not_retry(value):
    calls = []
    sleeps = []

    def exhausted():
        calls.append(1)
        raise _http_error(429, "slow down", {"Retry-After": value})

    with pytest.raises(transport.GitHubUnavailable) as failure:
        transport.execute_with_retry(exhausted, what="fixture", sleeper=sleeps.append)
    assert failure.value.attempts == 1
    assert calls == [1] and sleeps == []


def test_retry_after_is_not_clipped_to_request_deadline():
    calls = []
    sleeps = []

    def exhausted():
        calls.append(1)
        raise _http_error(429, "slow down", {"Retry-After": "7"})

    with transport.request_deadline(4, clock=lambda: 0):
        with pytest.raises(transport.RequestDeadlineExceeded, match="provider cooldown"):
            transport.execute_with_retry(exhausted, what="fixture", sleeper=sleeps.append)
    assert calls == [1] and sleeps == []


def test_expired_deadline_is_not_attributed_to_transport_attempts(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(transport, "_USAGE", {})
    monkeypatch.setattr(transport, "_CORE_RESET_BY_CREDENTIAL", {})
    monkeypatch.setattr(transport, "_CORE_RESERVE_SAMPLE", {})
    monkeypatch.setattr(transport, "_SEEN_GET_REQUESTS", set())

    def unavailable(*_args, **_kwargs):
        pytest.fail("an expired request must never enter urllib")

    monkeypatch.setattr(transport.urllib.request, "urlopen", unavailable)
    state = transport._REQUEST_DEADLINE.set((5.0, lambda: 5.0))
    try:
        with pytest.raises(transport.RequestDeadlineExceeded):
            transport.rest_json(
                url="https://api.github.com/repos/example/project/pulls/42",
                method="GET",
                headers={},
                data=None,
                token="fixture",
            )
    finally:
        transport._REQUEST_DEADLINE.reset(state)
    transport.emit_api_usage_summary()
    output = capsys.readouterr().err
    (row,) = json.loads(output.split("[Hunter GitHub API usage] ", 1)[1])["operations"]
    assert row["attempts"] == row["retry_attempts"] == 0
    assert row["budget_deferrals"] == {"request_deadline_exhausted": 1}


@pytest.mark.parametrize(
    "endpoint",
    [
        "actions/workflows/hunter-reviewer-collector.yml/runs?event=workflow_dispatch&per_page=50",
        "actions/workflows/codeql-default-setup-bridge.yml/runs?event=pull_request",
        "actions/runs/99/artifacts?per_page=100",
        "actions/artifacts/99/zip",
        "actions/jobs/99",
        "commits/" + "a" * 40 + "/pulls?per_page=2",
        "pulls/847/files?per_page=100",
        "pulls/847/reviews?per_page=100",
        "code-scanning/analyses?per_page=100",
        "contents/docs%2FCODE_WRITE_POLICY.json",
        "compare/" + "a" * 40 + "..." + "b" * 40,
        "",
    ],
)
def test_reconcile_authenticated_read_stop_covers_repository_surface(monkeypatch, tmp_path, endpoint):
    marker = tmp_path / "core-stop"
    marker.touch(mode=0o600)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKFLOW", "Hunter Governance Review Reconcile")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-job")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("HUNTER_RECONCILE_CORE_RESET_FILE", str(marker))
    monkeypatch.setattr(transport.time, "time", lambda: 1000.0)
    monkeypatch.setattr(transport, "_CORE_RESET_BY_CREDENTIAL", {})
    attempts = []

    def exhausted(request, *, timeout):
        attempts.append(request.full_url)
        raise _http_error(
            403,
            '{"message":"API rate limit exceeded for installation."}',
            {"X-RateLimit-Reset": "1060", "X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "0"},
        )

    monkeypatch.setattr(transport.urllib.request, "urlopen", exhausted)
    url = "https://api.github.com/repos/example/project" + ("/" + endpoint if endpoint else "")
    with pytest.raises(transport.GitHubUnavailable):
        transport.request_rest_json(url=url, method="GET", headers={}, data=None, token="fixture-job", what="fixture")
    assert marker.read_text() == "1060\n"
    transport._CORE_RESET_BY_CREDENTIAL.clear()
    with pytest.raises(transport.GitHubUnavailable) as stopped:
        transport.request_rest_json(
            url="https://api.github.com/repos/example/project/pulls/848",
            method="GET",
            headers={},
            data=None,
            token="fixture-job",
            what="new process fixture",
        )
    assert stopped.value.attempts == 0
    assert attempts == [url]


def test_reconcile_artifact_redirect_stops_before_storage_and_preserves_no_auth_forward(monkeypatch, tmp_path):
    marker = tmp_path / "core-stop"
    marker.touch(mode=0o600)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKFLOW", "Hunter Governance Review Reconcile")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-job")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("HUNTER_RECONCILE_CORE_RESET_FILE", str(marker))
    monkeypatch.setattr(transport.time, "time", lambda: 1000.0)
    monkeypatch.setattr(transport, "_CORE_RESET_BY_CREDENTIAL", {})
    req = urllib.request.Request("https://api.github.com/repos/example/project/actions/artifacts/3/zip")
    req.add_unredirected_header("Authorization", "Bearer fixture-job")
    handler = transport._ReconcileArtifactRedirect()
    target = "https://artifacts.example.invalid/archive.zip"
    redirected = handler.redirect_request(req, None, 302, "Found", {}, target)
    assert redirected is not None and redirected.get_header("Authorization") is None
    with pytest.raises(transport.GitHubUnavailable):
        handler.redirect_request(
            req,
            None,
            302,
            "Found",
            {"X-RateLimit-Reset": "1060", "X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "0"},
            target,
        )
    assert marker.read_text() == "1060\n"


def test_reconcile_cli_reads_one_same_repository_endpoint_without_retry(monkeypatch, tmp_path, capsys):
    marker = tmp_path / "core-stop"
    marker.touch(mode=0o600)
    for name, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_WORKFLOW": "Hunter Governance Review Reconcile",
        "GITHUB_REPOSITORY": "example/project",
        "GITHUB_TOKEN": "fixture-job",
        "RUNNER_TEMP": str(tmp_path),
        "HUNTER_RECONCILE_CORE_RESET_FILE": str(marker),
    }.items():
        monkeypatch.setenv(name, value)
    sent = []

    def fetch(**kwargs):
        sent.append((kwargs["url"], kwargs["policy"].attempts))
        return b'{"ok":true}'

    monkeypatch.setattr(transport, "request_rest_bytes", fetch)
    assert transport._reconcile_read_cli("repos/example/foreign/pulls") == 2
    assert transport._reconcile_read_cli("repos/example/project/%2e%2e/foreign/pulls") == 2
    assert transport._reconcile_read_cli("repos/example/project/actions/jobs/31") == 0
    assert capsys.readouterr().out == '{"ok":true}'
    assert sent == [("https://api.github.com/repos/example/project/actions/jobs/31", 1)]


@pytest.mark.parametrize(
    "endpoint", ["actions/jobs/43/rerun", "actions/workflows/hunter-reviewer-collector.yml/dispatches", "receipt"]
)
@pytest.mark.parametrize("status", [201, 204, 403, 429])
def test_reconcile_write_stops_next_request(monkeypatch, tmp_path, endpoint, status):
    marker = tmp_path / "stop"
    marker.touch(mode=0o600)
    for name, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_WORKFLOW": "Hunter Governance Review Reconcile",
        "GITHUB_REPOSITORY": "example/project",
        "GITHUB_TOKEN": "fixture",
        "RUNNER_TEMP": str(tmp_path),
        "HUNTER_RECONCILE_CORE_RESET_FILE": str(marker),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(transport.time, "time", lambda: 1000.0)
    monkeypatch.setattr(transport, "_CORE_RESET_BY_CREDENTIAL", {})
    calls = []
    base = "https://api.github.com/repos/example/project/"

    def send(request, *, timeout):
        calls.append(request)
        headers = {"X-RateLimit-Reset": "1060", "X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "0"}
        if status >= 400:
            raise _http_error(status, '{"message":"API rate limit exceeded"}', headers)
        response = io.BytesIO(b"" if status == 204 else b"{}")
        response.status = status
        response.headers = headers
        return response

    monkeypatch.setattr(transport.urllib.request, "urlopen", send)
    if endpoint == "receipt":
        context = "hunter-resolution-reconcile/12/1"
        assert transport._reconcile_receipt_cli("a" * 40, "untrusted") == 2
        assert transport._reconcile_receipt_cli("../bad", context) == 2
        assert transport._reconcile_receipt_cli("a" * 40, context) == int(status >= 400)
        assert calls[0].full_url == base + "statuses/" + "a" * 40
        assert json.loads(calls[0].data)["context"] == context
    else:
        try:
            transport.request_rest_json(
                url=base + endpoint,
                method="POST",
                headers={},
                data=b'{"inputs":{"pr_number":"847"}}',
                token="fixture",
                what="fixture",
                policy=transport.RetryPolicy(attempts=1),
            )
        except transport.GitHubUnavailable:
            assert status >= 400
    assert marker.read_text() == "1060\n"
    transport._CORE_RESET_BY_CREDENTIAL.clear()
    with pytest.raises(transport.GitHubUnavailable) as stopped:
        transport.request_rest_json(
            url=base + "pulls/848", method="GET", headers={}, data=None, token="fixture", what="fixture"
        )
    assert stopped.value.attempts == 0
    assert len(calls) == 1
