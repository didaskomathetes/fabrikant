"""Error classification (ADR 0035): failures.py — classes per source, text fallback, run selection.

The error patterns in the text tests come from real run records under `runs/` (2026-10).
"""

from __future__ import annotations

import subprocess
import urllib.error
from datetime import UTC, datetime, timedelta

import pytest
from helpers import http_error

from fabrikant.failures import (
    ConfigError,
    Failure,
    GitError,
    SetupError,
    StepFailure,
    classify_agent_error,
    classify_agent_output,
    classify_exception,
    classify_exit_code,
    classify_git_output,
    classify_http,
    describe_exit,
    failed,
    from_result,
    github_auth_blocked,
    github_auth_excerpt,
    is_auth_rejection,
    is_context_exhausted,
    is_github_auth_failure,
    is_signal_exit,
    is_strong_github_auth_failure,
    parse_kind,
    parse_retry_after,
    run_failure,
)
from fabrikant.hosting import HostingRefused
from fabrikant.runmodel import FailureKind as K

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------- Failure
def test_retry_after_only_kept_for_transient():
    assert Failure(K.TRANSIENT, NOW).retry_after == NOW
    assert Failure(K.ENVIRONMENT, NOW).retry_after is None
    assert Failure(K.OUTCOME, NOW).fields() == {"failure_kind": "outcome"}


def test_fields_serialize_retry_after_as_utc_iso():
    local = NOW.astimezone(datetime.now().astimezone().tzinfo)
    assert Failure(K.TRANSIENT, local).fields() == {
        "failure_kind": "transient",
        "retry_after": "2026-10-26T12:00:00+00:00",
    }


def test_failed_builds_step_result():
    res = failed("exit 1: rot", K.OUTCOME, exit_code=1, output="x")
    assert res == {"ok": False, "summary": "exit 1: rot", "exit_code": 1, "output": "x", "failure_kind": "outcome"}
    assert failed("s", Failure(K.TRANSIENT, NOW))["retry_after"] == NOW.isoformat()


# ---------------------------------------------------------------- Exit codes / HTTP
@pytest.mark.parametrize(
    ("code", "kind"),
    [
        (127, K.ENVIRONMENT),
        (126, K.ENVIRONMENT),
        (75, K.TRANSIENT),  # sysexits EX_TEMPFAIL
        (78, K.ENVIRONMENT),  # sysexits EX_CONFIG
        (1, K.UNKNOWN),
        (2, K.UNKNOWN),
        (None, K.UNKNOWN),
    ],
)
def test_exit_codes(code, kind):
    # Real: "exit 127: scripts/sonar-scan.sh: line 81: pysonar: command not found" (31× sonar-scan)
    assert classify_exit_code(code) is kind


@pytest.mark.parametrize(
    ("code", "signal"),
    [
        (-9, True),
        (-15, True),
        (137, True),
        (143, True),
        (192, True),
        (1, False),
        (127, False),
        (128, False),
        (193, False),
    ],
)
def test_is_signal_exit(code, signal):
    assert is_signal_exit(code) is signal


@pytest.mark.parametrize(
    ("code", "text"),
    [
        (0, "exit 0"),
        (1, "exit 1"),
        (128, "exit 128"),
        (-11, "signal SIGSEGV"),
        (139, "exit 139 (SIGSEGV)"),
        (134, "exit 134 (SIGABRT)"),
        (191, "exit 191 (signal 63)"),  # real-time signal with no name of its own in the enum
        (-63, "signal signal 63"),
        (193, "exit 193"),
    ],
)
def test_describe_exit(code, text):
    assert describe_exit(code) == text


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (429, K.TRANSIENT),
        (500, K.TRANSIENT),
        (502, K.TRANSIENT),
        (504, K.TRANSIENT),  # Real: "LLM call failed: HTTP Error 504: Gateway Time-out"
        (501, K.UNKNOWN),  # Not Implemented is not cured by a retry
        (505, K.UNKNOWN),
        (408, K.TRANSIENT),
        (401, K.ENVIRONMENT),
        (403, K.ENVIRONMENT),
        (402, K.ENVIRONMENT),  # payment required / quota exhausted
        (404, K.UNKNOWN),
        (422, K.UNKNOWN),  # Real: PR step "HTTP Error 422: Unprocessable Entity"
    ],
)
def test_http_status(status, kind):
    assert classify_http(status, now=NOW).kind is kind


def test_http_retry_after_seconds_and_date():
    assert classify_http(429, {"Retry-After": "120"}, now=NOW).retry_after == NOW + timedelta(seconds=120)
    date = classify_http(503, {"Retry-After": "Mon, 26 Oct 2026 13:00:00 GMT"}, now=NOW)
    assert date.retry_after == datetime(2026, 10, 26, 13, 0, tzinfo=UTC)
    assert classify_http(503, {"Retry-After": "someday"}, now=NOW).retry_after is None


def test_github_5xx_ignores_rate_limit_reset_while_quota_left():
    """GitHub sends X-RateLimit-* with every response — a 502 is not a rate limit, so no reset time."""
    reset = str(int((NOW + timedelta(minutes=50)).timestamp()))
    f = classify_http(502, {"X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": reset}, now=NOW)
    assert f.kind is K.TRANSIENT
    assert f.retry_after is None


def test_github_429_with_exhausted_quota_uses_reset():
    reset = int((NOW + timedelta(minutes=5)).timestamp())
    f = classify_http(429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)}, now=NOW)
    assert f.retry_after == NOW + timedelta(minutes=5)


def test_github_rate_limited_403_is_transient_with_reset():
    reset = int((NOW + timedelta(minutes=10)).timestamp())
    f = classify_http(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)}, now=NOW)
    assert f.kind is K.TRANSIENT
    assert f.retry_after == NOW + timedelta(minutes=10)


# ---------------------------------------------------------------- Exceptions
@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (http_error(503), K.TRANSIENT),
        (http_error(401), K.ENVIRONMENT),
        (http_error(402), K.ENVIRONMENT),
        (HostingRefused(401), K.ENVIRONMENT),
        (HostingRefused(403), K.ENVIRONMENT),
        (urllib.error.URLError("Name or service not known"), K.TRANSIENT),
        (ConnectionResetError(), K.TRANSIENT),
        (TimeoutError(), K.TRANSIENT),
        (TimeoutError(), K.TRANSIENT),
        # Real: "[Errno 2] No such file or directory: '…/.fabrikant/worktrees/fabrikant/…'"
        (FileNotFoundError(2, "No such file or directory"), K.ENVIRONMENT),
        (PermissionError(13, "Permission denied"), K.ENVIRONMENT),
        (subprocess.TimeoutExpired("sh", 600), K.UNKNOWN),
        (ValueError("flush of closed file"), K.UNKNOWN),  # Real: agent/error
        (ConfigError("pr-step: 'repo: owner/name' is missing"), K.ENVIRONMENT),
        (SetupError("Subpath x does not exist"), K.ENVIRONMENT),
        (StepFailure("x", K.OUTCOME), K.OUTCOME),
    ],
)
def test_classify_exception(exc, kind):
    assert classify_exception(exc).kind is kind


def test_http_exception_carries_retry_after():
    f = classify_exception(http_error(429, headers={"Retry-After": "30"}))
    assert f.kind is K.TRANSIENT
    assert f.retry_after is not None


def test_is_auth_rejection_ignores_rate_limited_403():
    """GitHub reports rate limits as 403; only a genuine credential rejection is an auth error."""
    assert is_auth_rejection(401)
    assert is_auth_rejection(403)
    assert not is_auth_rejection(403, {"X-RateLimit-Remaining": "0"})
    assert not is_auth_rejection(404)


def test_typed_errors_keep_their_base_types():
    """Existing callers catch ValueError/RuntimeError — the typed errors stay compatible."""
    assert isinstance(ConfigError("x"), ValueError)
    assert isinstance(SetupError("x"), RuntimeError)
    assert isinstance(GitError("x", ""), RuntimeError)


# ---------------------------------------------------------------- git fallback
@pytest.mark.parametrize(
    ("stderr", "kind"),
    [
        # Real (4×): git fetch network error
        (
            "fatal: unable to access 'https://github.com/didaskomathetes/fabrikant.git/': "
            "Could not resolve host: github.com",
            K.TRANSIENT,
        ),
        ("error: RPC failed; curl 56 GnuTLS recv error\nfatal: early EOF", K.TRANSIENT),
        ("fatal: unable to access '…': The requested URL returned error: 502", K.TRANSIENT),
        # Real (issue #1199): dropped TLS handshake, GnuTLS and OpenSSL wordings
        (
            "git fetch (token) failed: fatal: unable to access 'https://github.com/o/r/': "
            "GnuTLS, handshake failed: Internal error",
            K.TRANSIENT,
        ),
        ("fatal: unable to access '…': gnutls_handshake() failed: Error in the pull function.", K.TRANSIENT),
        (
            "fatal: unable to access '…': OpenSSL SSL_connect: SSL_ERROR_SYSCALL in connection to github.com:443",
            K.TRANSIENT,
        ),
        ("fatal: unable to access '…': OpenSSL SSL_connect: SSL_ERROR_ZERO_RETURN", K.TRANSIENT),
        (
            "fatal: unable to access '…': error:0A000126:SSL routines::unexpected eof while reading",
            K.TRANSIENT,
        ),
        (
            "fatal: unable to access '…': TLS connect error: error:0A000126:SSL routines::unexpected eof while reading",
            K.TRANSIENT,
        ),
        ("fatal: unable to access '…': SSL connection timeout", K.TRANSIENT),
        ("error:0A000410:SSL routines::sslv3 alert handshake failure", K.TRANSIENT),
        # Real: expired/wrong token
        (
            "remote: Invalid username or token. Password authentication is not supported for Git operations.\n"
            "fatal: Authentication failed for 'https://github.com/didaskomathetes/fabrikant.git/'",
            K.ENVIRONMENT,
        ),
        ("fatal: unable to access '…': The requested URL returned error: 403", K.ENVIRONMENT),
        ("remote: 401 Bad credentials", K.ENVIRONMENT),
        ("remote: token expired", K.ENVIRONMENT),
        ("remote: token was revoked", K.ENVIRONMENT),
        ("the token is invalid", K.ENVIRONMENT),
        ("remote: 401 Unauthorized", K.ENVIRONMENT),
        # TLS/proxy configuration: permanent, needs a human
        ("fatal: unable to access '…': SSL certificate problem: self-signed certificate", K.ENVIRONMENT),
        ("fatal: unable to access '…': SSL certificate problem: certificate has expired", K.ENVIRONMENT),
        ("fatal: unable to access '…': SSL certificate problem: unable to get local issuer certificate", K.ENVIRONMENT),
        (
            "fatal: unable to access '…': SSL: no alternative certificate subject name matches target host name",
            K.ENVIRONMENT,
        ),
        (
            "fatal: unable to access '…': gnutls_handshake() failed: Error in the certificate verification.",
            K.ENVIRONMENT,
        ),
        (
            "fatal: unable to access '…': The certificate is not trusted. The certificate issuer is unknown.",
            K.ENVIRONMENT,
        ),
        (
            "fatal: unable to access '…': SSL: certificate subject name 'x' does not match target hostname 'y'",
            K.ENVIRONMENT,
        ),
        (
            "fatal: unable to access '…': certificate subject name 'x' (does not match target hostname 'y')",
            K.ENVIRONMENT,
        ),
        (
            "fatal: unable to access '…': OpenSSL SSL_read: error:0A000418:SSL routines::tlsv1 alert unknown ca",
            K.ENVIRONMENT,
        ),
        (
            "fatal: unable to access '…': OpenSSL SSL_read: error:0A000416:SSL routines::tlsv13 alert certificate required",
            K.ENVIRONMENT,
        ),
        ("fatal: unable to access '…': Could not resolve proxy: proxy.local", K.ENVIRONMENT),
        # "unable to access" alone (prefix of every https error) decides nothing
        ("fatal: unable to access '…': something unexpected", K.UNKNOWN),
        # Real: branch does not exist on the remote — neither network nor auth
        ("fatal: couldn't find remote ref refs/heads/opencode-2x-dual-support", K.UNKNOWN),
        ("", K.UNKNOWN),
    ],
)
def test_git_output(stderr, kind):
    assert classify_git_output(stderr) is kind
    assert GitError("git fetch failed", stderr).failure.kind is kind


# ---------------------------------------------------------------- Agent-CLI fallback
@pytest.mark.parametrize(
    ("text", "kind"),
    [
        # Real: opencode provider.transport
        (
            "{'type': 'provider.transport', 'message': 'Connection lost while reading the response: "
            "ECONNRESET: The socket connection",
            K.TRANSIENT,
        ),
        # Context window full: a retry with the same prompt fails again → outcome
        ("API Error: 400 prompt is too long: 212345 tokens > 200000 maximum", K.OUTCOME),
        ("Error: context_length_exceeded", K.OUTCOME),
        ("Your input exceeds the context window of this model.", K.OUTCOME),
        ("This model's maximum context length is 128000 tokens", K.OUTCOME),
        ("ContextOverflowError: context overflow", K.OUTCOME),
        ("API Error: 529 overloaded_error", K.TRANSIENT),
        ("Error: 429 Too Many Requests", K.TRANSIENT),
        ("API Error: 500 Internal error", K.TRANSIENT),
        ('API Error: 401 {"type":"error"}', K.AUTH),
        # Real: claude_code with a revoked or invalid login
        ("Failed to authenticate: OAuth token revoked. Please log in again...", K.AUTH),
        ("Failed to authenticate. API Error: 401 Invalid bearer token", K.AUTH),
        ("OAuth token has expired. Please run /login", K.AUTH),
        ("Added a test for the OAuth token refresh", K.UNKNOWN),
        # Numbers without HTTP context (e.g. in claude_code agent output) are not a status code
        ("Fixed 401 lint findings in 502 files", K.UNKNOWN),
        ("You exceeded your current quota: insufficient_quota", K.ENVIRONMENT),
        ("You exceeded your current quota, please check your plan and billing details.", K.ENVIRONMENT),
        # Limits without an announced reset need a human; with a reset they heal by themselves
        ("Claude AI usage limit reached", K.ENVIRONMENT),
        ("Claude usage limit reached. Your limit will reset at 5pm (Europe/Berlin).", K.TRANSIENT),
        ("5-hour limit reached ∙ resets 3pm", K.TRANSIENT),
        ("Quota exceeded for quota metric 'Generate Content API requests per minute'", K.TRANSIENT),
        ("429 RESOURCE_EXHAUSTED: Quota exceeded for metric requests per day", K.TRANSIENT),
        ("Quota exceeded. Upgrade your plan.", K.ENVIRONMENT),
        ("Error: 401 Unauthorized", K.ENVIRONMENT),
        # GitHub credentials expired during a long sandbox run (#534)
        (
            "Blocked — push and replies not posted: the sandbox GitHub token expired during the run "
            "(401 Bad credentials, exp passed; no refresh material in the sandbox).",
            K.ENVIRONMENT,
        ),
        ("HTTP 401: Bad credentials", K.ENVIRONMENT),
        ("remote: Invalid username or token", K.ENVIRONMENT),
        ("remote: token expired", K.ENVIRONMENT),
        ("fatal: Authentication failed for 'https://github.com/x/y'", K.ENVIRONMENT),
        # Technical terms in agent output are not an error pattern
        ("Refactored billing.py and the unauthorized-access handler", K.UNKNOWN),
        ("Your credit balance is too low to access the Anthropic API", K.ENVIRONMENT),
        # Real: copilot with an unavailable model
        ('Error: Model "gpt-5-mini" from --model flag is not available.', K.ENVIRONMENT),
        # Real: an interrupted/truncated OpenAI chat stream (opencode CLI, #290)
        ("OpenAI Chat stream ended without finish_reason", K.TRANSIENT),
        ("stream closed without a finish_reason", K.TRANSIENT),
        ("Response stream ended without finish reason", K.TRANSIENT),
        # Real, unresolved (issue #289: investigate first) → deliberately not transient
        ('{"duration_api_ms":0,"stop_reason":"stop_sequence","session_id":"0862d802"', K.UNKNOWN),
        ('{"type":"session.mcp_server_status_changed","data":{"serverName":"github-mcp-server"}}', K.UNKNOWN),
        ("{'type': 'provider.internal', 'message': 'Context size has been exceeded.'", K.UNKNOWN),
        ("", K.UNKNOWN),
    ],
)
def test_agent_output(text, kind):
    assert classify_agent_output(text).kind is kind


@pytest.mark.parametrize(
    ("error_type", "error_code", "kind"),
    [
        ("quota", "", K.ENVIRONMENT),
        ("authentication", "", K.AUTH),
        ("authorization", "", K.ENVIRONMENT),
        ("policy", "", K.ENVIRONMENT),
        ("context_limit", "", K.OUTCOME),
        ("rate_limit", "", K.TRANSIENT),
        ("rate_limit", "user_weekly_rate_limited", K.ENVIRONMENT),
        ("rate_limit", "user_monthly_rate_limited", K.ENVIRONMENT),
        ("rate_limit", "user_yearly_rate_limited", K.ENVIRONMENT),
    ],
)
def test_structured_agent_error_types(error_type, error_code, kind):
    failure = classify_agent_error(error_type, error_code)
    assert failure.kind is kind
    assert failure.retry_after is None  # structured fields carry no reset time


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (429, K.TRANSIENT),
        (500, K.TRANSIENT),
        (503, K.TRANSIENT),
        (401, K.AUTH),
        (403, K.ENVIRONMENT),
        (402, K.ENVIRONMENT),
    ],
)
def test_structured_agent_error_status_fallback(status, kind):
    assert classify_agent_error("query", "", status).kind is kind
    assert classify_agent_error(None, None, str(status)).kind is kind


def test_structured_agent_error_falls_through_to_text():
    # `query` and unrecognised types are not usable signals; an unknown status falls through too.
    assert classify_agent_error("query", "", 404, "You have exceeded your monthly quota").kind is K.ENVIRONMENT
    assert classify_agent_error("nonsense", "", None, "429 Too Many Requests").kind is K.TRANSIENT
    assert classify_agent_error(None, None, True, "context window exceeded").kind is K.OUTCOME
    assert classify_agent_error(None, None, "nope", "unknown error").kind is K.UNKNOWN


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("You have exceeded your monthly quota", K.ENVIRONMENT),
        ("You have exceeded your weekly quota", K.ENVIRONMENT),
        ("You have exceeded the yearly quota", K.ENVIRONMENT),
        ("You have exceeded your monthly quota. Limit will reset in 10 minutes.", K.TRANSIENT),
        ("You have exceeded your monthly quota; prompt is too long", K.OUTCOME),
    ],
)
def test_quota_wording_and_precedence(text, kind):
    assert classify_agent_output(text).kind is kind


def test_claude_usage_limit_carries_reset_time():
    reset = int((NOW + timedelta(hours=2)).timestamp())
    f = classify_agent_output(f"Claude AI usage limit reached|{reset}")
    assert f.kind is K.TRANSIENT
    assert f.retry_after == NOW + timedelta(hours=2)


@pytest.mark.parametrize(
    ("text", "hit"),
    [
        ("Blocked: 401 Bad credentials", True),
        ("the sandbox GitHub token expired during the run", True),
        ("not logged into any GitHub hosts", True),
        ("Fixed the expired token refresh test", False),
        ("", False),
    ],
)
def test_is_github_auth_failure(text, hit):
    assert is_github_auth_failure(text) is hit


@pytest.mark.parametrize(
    ("text", "blocked"),
    [
        (
            "Blocked — push and replies not posted: the sandbox GitHub token expired during the run (401)",
            True,
        ),
        ("Push failed: 401 Unauthorized", True),
        ("Could not push the commit: bad credentials", True),
        ("Fixed the 401 Unauthorized handler", False),
        ("handled the case where the token expired", False),
        ("Added a test for an invalid token response", False),
        ("I was unable to reproduce the token expired bug, but added a regression test", False),
        ("Fixed the blocked queue; the test covers bad credentials", False),
        ("The token expired test is fixed. The docs were not updated.", False),
        ("- Fixed the token expired test\n- Docs not updated", False),
        ("Unable to push: the token expired", True),
        ("The replies were not posted because the\nsandbox token expired.", True),
        ("", False),
    ],
)
def test_github_auth_blocked_requires_a_failed_action_in_the_same_sentence(text, blocked):
    result = github_auth_blocked(text)
    assert (result is not None) is blocked


@pytest.mark.parametrize(
    "text",
    [
        "HTTP 401: Bad credentials (https://api.github.com/graphql)",
        "gh: Bad credentials (HTTP 401)",
        "pushing\nfatal: unable to access 'https://github.com/x/y/': The requested URL returned error: 401",
        "fatal: Authentication failed for 'https://github.com/x/y/'",
        "GraphQL: Resource not accessible by integration (addComment)",
        '{"message": "Bad credentials", "status": "401"}',
        "You are not logged into any GitHub hosts. To log in, run: gh auth login",
        "To get started with GitHub CLI, please run:  gh auth login",
    ],
)
def test_is_strong_github_auth_failure_knows_the_client_errors(text):
    assert is_strong_github_auth_failure(text)


@pytest.mark.parametrize(
    "text",
    [
        '    r"bad credentials|invalid username or token"',
        "tests/test_x.py:12:        remote: token expired",
        '+        ("remote: token expired", K.ENVIRONMENT),',
        "401 Unauthorized",
        "remote: Counting objects: 100% (401/401), done.",
    ],
)
def test_is_strong_github_auth_failure_ignores_quoted_phrases(text):
    assert not is_strong_github_auth_failure(text)


def test_github_auth_excerpt_prefers_the_error_line_over_a_bare_phrase():
    text = "the token expired case\n" + "x" * 200 + "\nremote: Bad credentials\n" + "y" * 200
    assert github_auth_excerpt(text, 100).startswith("remote: Bad credentials")
    assert github_auth_excerpt("all good", 100) == ""


def test_is_strong_github_auth_failure_distinguishes_error_form_from_prose():
    assert is_strong_github_auth_failure("fatal: remote: 401 Unauthorized")
    assert is_strong_github_auth_failure("remote: token expired")
    assert not is_strong_github_auth_failure("Fixed the 401 Unauthorized handler")
    assert not is_strong_github_auth_failure("")


# ---------------------------------------------------------------- Reading
def test_parse_kind_defaults_to_unknown():
    assert parse_kind(None) is K.UNKNOWN
    assert parse_kind("") is K.UNKNOWN
    assert parse_kind("bogus") is K.UNKNOWN
    assert parse_kind("transient") is K.TRANSIENT


def test_parse_retry_after():
    assert parse_retry_after("2026-10-26T12:00:00+00:00") == NOW
    assert parse_retry_after("2026-10-26T12:00:00") == NOW  # no offset = UTC
    assert parse_retry_after("no date") is None
    assert parse_retry_after(None) is None


def test_retry_blocked_fields_only_when_true():
    assert Failure(K.TRANSIENT, retry_blocked=True).fields() == {
        "failure_kind": "transient",
        "retry_blocked": True,
    }
    assert Failure(K.TRANSIENT, retry_blocked=False).fields() == {"failure_kind": "transient"}
    res = failed("blocked", Failure(K.TRANSIENT, retry_blocked=True))
    assert res["failure_kind"] == "transient" and res["retry_blocked"] is True


def test_from_result():
    assert from_result({"ok": False}).kind is K.UNKNOWN
    res = {"ok": False, "failure_kind": "transient", "retry_after": NOW.isoformat()}
    assert from_result(res) == Failure(K.TRANSIENT, NOW)
    blocked = from_result({"ok": False, "failure_kind": "transient", "retry_blocked": True})
    assert blocked == Failure(K.TRANSIENT, retry_blocked=True)
    assert from_result({"ok": False, "failure_kind": "transient", "retry_blocked": "true"}).retry_blocked is False


# ---------------------------------------------------------------- Run class
def _step(status, kind=None, retry_after=None):
    s = {"name": "s", "status": status}
    if kind:
        s["failure_kind"] = kind
    if retry_after:
        s["retry_after"] = retry_after
    return s


def test_run_takes_aborting_step():
    steps = [_step("pass"), _step("fail", "outcome"), _step("error", "environment")]
    assert run_failure(steps, aborted_by=2).kind is K.ENVIRONMENT


def test_run_without_abort_takes_first_failed_step():
    """Only gate:false steps failed → the first failed step's class."""
    steps = [_step("fail", "outcome"), _step("pass"), _step("timeout", "unknown")]
    assert run_failure(steps, aborted_by=None).kind is K.OUTCOME


def test_run_without_failed_step_is_unknown():
    assert run_failure([_step("pass")], aborted_by=None) == Failure(K.UNKNOWN)


def test_run_legacy_step_without_kind_is_unknown():
    assert run_failure([_step("fail")], aborted_by=0).kind is K.UNKNOWN


def test_run_retry_after_is_latest_value():
    early, late = "2026-10-26T12:00:00+00:00", "2026-10-26T14:00:00+00:00"
    steps = [_step("fail", "transient", early), _step("fail", "transient", late)]
    assert run_failure(steps, aborted_by=1).retry_after == datetime(2026, 10, 26, 14, 0, tzinfo=UTC)


def test_run_retry_after_dropped_unless_transient():
    steps = [_step("fail", "transient", "2026-10-26T12:00:00+00:00"), _step("error", "environment")]
    assert run_failure(steps, aborted_by=1) == Failure(K.ENVIRONMENT)


def test_run_retry_blocked_propagates_from_any_failed_step():
    blocked = _step("fail", "transient") | {"retry_blocked": True}
    steps = [blocked, _step("fail", "transient")]
    failure = run_failure(steps, aborted_by=None)
    assert failure == Failure(K.TRANSIENT, retry_blocked=True)
    assert failure.fields()["retry_blocked"] is True
    # Only an explicit True blocks; other values are ignored.
    assert run_failure([_step("fail", "transient") | {"retry_blocked": "yes"}], aborted_by=None).retry_blocked is False


@pytest.mark.parametrize(
    ("text", "hit"),
    [
        ("Prompt is too long", True),
        ("context window exceeded", True),
        ("I read the context of the PR", False),
        ("", False),
    ],
)
def test_is_context_exhausted(text, hit):
    assert is_context_exhausted(text) is hit
