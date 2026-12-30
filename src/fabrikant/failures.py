"""Failure classification of failed steps and runs (ADR 0035).

Classification happens at the source: steps report ``failure_kind`` (and for ``transient`` optionally
``retry_after``) in the step result (:func:`failed`) or raise a :class:`StepFailure`. Typed
exceptions (HTTP status, network errors, missing files) are mapped by :func:`classify_exception`.

Text classification exists only as a narrowly bounded fallback for output of foreign CLIs
(agent/LLM CLIs, ``git``) — exclusively in this module (:func:`classify_agent_output`,
:func:`classify_git_output`). The default is always :attr:`FailureKind.UNKNOWN`.
"""

from __future__ import annotations

import re
import signal
import urllib.error
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Protocol

from .runs.model import FAILED_STEP_STATUSES, FailureKind

# Shell exit codes that mean a broken environment: 126 = not executable, 127 = not found.
ENVIRONMENT_EXIT_CODES = frozenset({126, 127})
# sysexits.h: scripts report their failure class themselves via the exit code (takes precedence over the spec's `failure_kind`).
EX_TEMPFAIL = 75  # temporary error, try again later
EX_CONFIG = 78  # configuration error
_EXIT_CODE_KINDS = {
    **dict.fromkeys(ENVIRONMENT_EXIT_CODES, FailureKind.ENVIRONMENT),
    EX_TEMPFAIL: FailureKind.TRANSIENT,
    EX_CONFIG: FailureKind.ENVIRONMENT,
}
# HTTP statuses where a later attempt plausibly changes something (timeout, rate limit, server error).
TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429})
AUTH_HTTP_STATUSES = frozenset({401, 403})
# Payment required: quota/billing exhausted, an operator has to intervene.
PAYMENT_REQUIRED_HTTP_STATUS = 402
_SERVER_ERROR_MIN = 500
# 5xx that a retry does not heal (method or HTTP version not supported by the server).
_PERMANENT_SERVER_STATUSES = frozenset({501, 505})
# Classes a spec may set for exit codes ≠ 0 of a shell step (`failure_kind:`); `interrupted`
# only arises from external abort, `unknown` is the default anyway.
SPEC_FAILURE_KINDS = frozenset({"transient", "environment", "outcome"})
# Death by signal n: exit 128+n (shell convention) or -n (``subprocess``); highest signal number on Linux.
_SIGNAL_EXIT_BASE = 128
_MAX_SIGNAL = 64

_F = FailureKind


class Headers(Protocol):
    """HTTP header access (``Mapping`` or ``email.message.Message`` from ``HTTPError.headers``)."""

    def get(self, name: str, /) -> str | None: ...


@dataclass(frozen=True, slots=True)
class Failure:
    """Class of a failure plus earliest sensible retry time (only for ``transient``).

    ``retry_blocked`` reports a known runtime class while explicitly withholding automatic retries:
    the class is meaningful (e.g. ``transient``), but a restart or run retry could repeat external
    effects the agent may already have performed."""

    kind: FailureKind = FailureKind.UNKNOWN
    retry_after: datetime | None = None
    retry_blocked: bool = False

    def __post_init__(self) -> None:
        if self.kind is not FailureKind.TRANSIENT and self.retry_after is not None:
            object.__setattr__(self, "retry_after", None)  # ADR 0035: only allowed for transient

    def fields(self) -> dict[str, str | bool]:
        """Fields for step result or record: ``failure_kind`` and, if known, ``retry_after`` (ISO, UTC)
        and ``retry_blocked``."""
        out: dict[str, str | bool] = {"failure_kind": self.kind.value}
        if self.retry_after is not None:
            out["retry_after"] = self.retry_after.astimezone(UTC).isoformat()
        if self.retry_blocked:
            out["retry_blocked"] = True
        return out


class StepFailure(Exception):
    """Typed error with class; the engine takes ``failure`` instead of interpreting the text."""

    def __init__(self, message: str, kind: FailureKind = FailureKind.UNKNOWN, retry_after: datetime | None = None):
        super().__init__(message)
        self.failure = Failure(kind, retry_after)


class ConfigError(StepFailure, ValueError):
    """Invalid step/spec configuration (``environment``); remains a ``ValueError`` for existing callers."""

    def __init__(self, message: str):
        super().__init__(message, FailureKind.ENVIRONMENT)


class SetupError(StepFailure, RuntimeError):
    """Run work environment cannot be established (subpath missing in worktree, project/loop unknown, spec
    broken) → ``environment``; remains a ``RuntimeError`` for existing callers."""

    def __init__(self, message: str):
        super().__init__(message, FailureKind.ENVIRONMENT)


class GitError(StepFailure, RuntimeError):
    """Failed ``git`` call; the class comes from :func:`classify_git_output` (stderr)."""

    def __init__(self, message: str, output: str):
        super().__init__(message, classify_git_output(output))


class GitPermissionRefused(GitError):
    """A push the host refused for a missing permission; callers may report it as a step result."""


def failed(summary: str, kind: FailureKind | Failure, **extra: Any) -> dict:
    """Step result ``ok: False`` with failure class (ADR 0035): ``failed("…", FailureKind.OUTCOME, output=…)``."""
    failure = kind if isinstance(kind, Failure) else Failure(kind)
    return {"ok": False, "summary": summary, **extra, **failure.fields()}


# Exit code with which a custom script reports its class (inverse of :func:`classify_exit_code`).
_KIND_EXIT_CODES = {FailureKind.TRANSIENT: EX_TEMPFAIL, FailureKind.ENVIRONMENT: EX_CONFIG}
EXIT_UNKNOWN = 1


def exit_code(kind: FailureKind) -> int:
    """Class → exit code for Python shell steps: ``transient`` → 75, ``environment`` → 78, otherwise 1.

    ``interrupted`` only arises from outside, ``outcome`` has no exit-code convention (→ ``unknown``)."""
    return _KIND_EXIT_CODES.get(kind, EXIT_UNKNOWN)


def classify_exit_code(code: int | None) -> FailureKind:
    """Shell exit code → class: 126/127 (not executable/found) and 78 (EX_CONFIG) → ``environment``,
    75 (EX_TEMPFAIL) → ``transient``; anything else the shell cannot interpret → ``unknown``."""
    return _EXIT_CODE_KINDS.get(code, _F.UNKNOWN) if code is not None else _F.UNKNOWN


def is_signal_exit(code: int) -> bool:
    """True if the process died from a signal (OOM kill, SIGTERM, …): says nothing about its result."""
    return code < 0 or _SIGNAL_EXIT_BASE < code <= _SIGNAL_EXIT_BASE + _MAX_SIGNAL


def describe_exit(code: int) -> str:
    """Exit code for humans: ``exit 1``, ``signal SIGSEGV`` (``subprocess``: -11) or
    ``exit 139 (SIGSEGV)`` (shell/``docker run``: 128+n). Unknown signal numbers stay numbers."""
    if not is_signal_exit(code):
        return f"exit {code}"
    number = -code if code < 0 else code - _SIGNAL_EXIT_BASE
    try:
        name = signal.Signals(number).name
    except ValueError:
        name = f"signal {number}"
    return f"signal {name}" if code < 0 else f"exit {code} ({name})"


def _retry_after_header(headers: Headers | None, now: datetime) -> datetime | None:
    """``Retry-After`` (seconds or HTTP date) or GitHub's ``X-RateLimit-Reset`` (epoch) → point in time.

    ``X-RateLimit-Reset`` counts only for an exhausted quota (``X-RateLimit-Remaining: 0``): GitHub sends
    the headers with every response, so a 5xx would otherwise carry the rate-limit window's reset as ``retry_after``."""
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if raw:
        if raw.strip().isdigit():
            return now + timedelta(seconds=int(raw.strip()))
        try:
            return parsedate_to_datetime(raw).astimezone(UTC)
        except (TypeError, ValueError):
            return None
    reset = headers.get("X-RateLimit-Reset")
    if _rate_limit_exhausted(headers) and reset and reset.strip().isdigit():
        return datetime.fromtimestamp(int(reset.strip()), UTC)
    return None


def _rate_limit_exhausted(headers: Headers) -> bool:
    """GitHub's primary rate limit is exhausted (``X-RateLimit-Remaining: 0``)."""
    return (headers.get("X-RateLimit-Remaining") or "").strip() == "0"


def _rate_limited(headers: Headers | None) -> bool:
    """GitHub also reports rate limits as 403 — recognizable by ``Retry-After`` or ``X-RateLimit-Remaining: 0``."""
    if headers is None:
        return False
    return bool(headers.get("Retry-After")) or _rate_limit_exhausted(headers)


def classify_http(status: int, headers: Headers | None = None, now: datetime | None = None) -> Failure:
    """HTTP status (+ headers) → class.

    408/425/429/5xx (except 501/505) and rate-limited 403 → ``transient`` (with ``retry_after`` from the header);
    other 401/403/402 → ``environment``; the rest (404, 409, 422, 501, …) → ``unknown`` (domain-specific per step)."""
    now = now or datetime.now(UTC)
    server_error = status >= _SERVER_ERROR_MIN and status not in _PERMANENT_SERVER_STATUSES
    if status in TRANSIENT_HTTP_STATUSES or server_error or (status == 403 and _rate_limited(headers)):
        return Failure(_F.TRANSIENT, _retry_after_header(headers, now))
    if status in AUTH_HTTP_STATUSES or status == PAYMENT_REQUIRED_HTTP_STATUS:
        return Failure(_F.ENVIRONMENT)
    return Failure(_F.UNKNOWN)


def is_auth_rejection(status: int, headers: Headers | None = None) -> bool:
    """Whether the host rejected the credentials (401/403), as opposed to a rate-limited 403.

    Adapters use this to translate only a real credential rejection into
    :class:`~fabrikant.hosting.base.HostingRefused`; a rate-limited 403 stays an HTTP error
    so the normal retry classification applies.
    """
    return status in AUTH_HTTP_STATUSES and classify_http(status, headers).kind is _F.ENVIRONMENT


def classify_exception(exc: BaseException) -> Failure:
    """Exception → class, exclusively via the type (and typed fields like the HTTP status)."""
    if isinstance(exc, StepFailure):
        return exc.failure
    # A typed error can carry its own class (e.g. the hosting port errors, ADR 0076):
    # the error declares its failure_kind, so this module needs no knowledge of hosting
    # and no import cycle is hidden behind a lazy import.
    kind = getattr(exc, "failure_kind", None)
    if isinstance(kind, _F):
        return Failure(kind)
    if isinstance(exc, urllib.error.HTTPError):
        return classify_http(exc.code, exc.headers)
    if isinstance(exc, (urllib.error.URLError, ConnectionError, TimeoutError)):
        return Failure(_F.TRANSIENT)
    if isinstance(exc, (FileNotFoundError, PermissionError, NotADirectoryError)):
        return Failure(_F.ENVIRONMENT)  # missing tool/file or missing permissions
    # Remainder, also subprocess.TimeoutExpired: whether a command hung or was merely slow is open.
    return Failure(_F.UNKNOWN)


# ---------------------------------------------------------------- structured agent CLI errors
# Copilot CLI `session.error` event (`errorType`/`errorCode`/`statusCode`): structured fields win over text.
_STRUCTURED_AGENT_ERROR_TYPES = {
    "quota": _F.ENVIRONMENT,
    "authentication": _F.AUTH,
    "authorization": _F.ENVIRONMENT,
    "policy": _F.ENVIRONMENT,
    "context_limit": _F.OUTCOME,
}
# A rate limit that names a long window (e.g. `user_weekly_rate_limited`) does not heal on a short retry.
_LONG_WINDOW_RATE_LIMIT = re.compile(r"weekly|monthly|yearly", re.IGNORECASE)


def _parse_status_code(value: object) -> int | None:
    """Structured HTTP status field → int; missing or malformed → None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def classify_agent_error(
    error_type: object = None,
    error_code: object = None,
    status_code: object = None,
    text: str = "",
) -> Failure:
    """Structured agent-CLI error fields → class, falling back to HTTP status and then text.

    Recognized ``error_type`` values map directly (``rate_limit`` with a long-window ``error_code`` is
    ``environment``); ``query`` or unknown values fall through. Without a usable type, ``status_code``
    decides (401 → ``auth``, 402/403 → ``environment``, 429/5xx → ``transient``); other statuses fall
    through to :func:`classify_agent_output`. Structured fields carry no reset time, so no ``retry_after``.
    """
    etype = str(error_type or "").strip().lower()
    if etype == "rate_limit":
        if _LONG_WINDOW_RATE_LIMIT.search(str(error_code or "")):
            return Failure(_F.ENVIRONMENT)
        return Failure(_F.TRANSIENT)
    if (kind := _STRUCTURED_AGENT_ERROR_TYPES.get(etype)) is not None:
        return Failure(kind)
    status = _parse_status_code(status_code)
    if status is not None:
        if status == 401:
            return Failure(_F.AUTH)
        failure = classify_http(status)
        if failure.kind is not _F.UNKNOWN:
            return failure
    return classify_agent_output(text)


# ---------------------------------------------------------------- text fallback (foreign CLIs only)
# Order matters (ADR 0035 no. 1): limits with announced reset → transient, before exhausted
# quotas/auth → environment (including "usage limit reached" without reset), before the remaining transient patterns.
# Status codes only with context ("API Error: 401", "status 503"): otherwise every number in the agent text matches.
_HTTP_CODE_CONTEXT = r"(?:error|status|http)\W{0,3}"
_AGENT_SELF_RESETTING = re.compile(
    r"limit will reset|limit reached\W{1,5}resets (?:at |in )?\d|quota exceeded\b[^\n]{0,160}?\bper (?:second|minute|hour|day)\b",
    re.IGNORECASE,
)
_AGENT_AUTH = re.compile(
    # A dead OAuth login ("OAuth token revoked. Please log in again") carries no status code.
    r"oauth token (?:has |was )?(?:been )?(?:revoked|expired)|"
    r"failed to authenticate|please log in again|please run /login|not logged in"
    rf"|invalid api key|authentication_error|invalid bearer token|{_HTTP_CODE_CONTEXT}401\b|401 unauthorized",
    re.IGNORECASE,
)
# A code-host credential failure (GitHub 401 "Bad credentials", expired installation token, missing login).
# Also used for a cleanly-ended agent session whose final answer reports that its GitHub work was blocked (#534):
# the run must not be recorded as a pass when push/reply never landed.
_GITHUB_AUTH_PHRASE = (
    r"bad credentials|invalid username or (?:password|token)|authentication failed"
    r"|(?:github|installation|sandbox|oauth|access|auth)\s+(?:\w+\s+){0,2}token\s+(?:(?:has|was|is)\s+)?(?:been\s+)?"
    r"(?:expired|revoked|invalid)"
    r"|\btoken\s+(?:(?:has|was|is)\s+)?(?:been\s+)?(?:expired|revoked|invalid)\b"
    r"|(?:expired|revoked|invalid)\s+(?:github|installation|sandbox|oauth|access|auth)\s+(?:\w+\s+){0,2}token\b"
    r"|not logged (?:in|into) (?:to )?(?:any )?github|gh auth login|requires authentication"
    r"|resource not accessible by integration"
    rf"|401 unauthorized|{_HTTP_CODE_CONTEXT}401\b"
)
_GITHUB_AUTH_FAILURE = re.compile(_GITHUB_AUTH_PHRASE, re.IGNORECASE)
# The same failure as git, gh or curl print it: the phrase on a line that starts with the client's own error prefix.
# Needed where the output alone must prove the failure (a call that reports success, a CLI's stderr): source code,
# grep hits and test output quote the bare phrases too, but not at the start of a line in this form.
_STRONG_GITHUB_AUTH_FAILURE = re.compile(
    rf"^[ \t]{{0,20}}(?:(?:fatal|remote|error|gh|curl|graphql):[^\n]{{0,200}}?(?:{_GITHUB_AUTH_PHRASE})"
    r"|http 401\b|\{\s*\"message\":\s*\"bad credentials"
    r"|you are not logged into any github|to get started with github cli)",
    re.IGNORECASE | re.MULTILINE,
)
# Context kept in front of a bare auth phrase when an excerpt has to be cut around it.
_GITHUB_AUTH_EXCERPT_LEAD = 100
# A final answer only means the deliverable was blocked when the failed GitHub action is named in the same sentence
# as the auth phrase (#534) — not when normal prose merely mentions "401 Unauthorized" or an expired token.
_GITHUB_AUTH_BLOCKED = re.compile(
    r"\bnot\s+(?:posted|pushed|created|updated|commented|replied|landed)\b"
    r"|\bpush\s+(?:failed|rejected)\b|\b(?:reply|comment|post)\s+(?:failed|rejected)\b"
    r"|\b(?:failed|unable)\s+to\s+(?:push|post|reply|comment|authenticate)\b"
    r"|\b(?:could\s+not|couldn't)\s+(?:push|post|reply|comment|authenticate|land)\b"
    r"|\bnever\s+landed\b|\bdid\s+not\s+(?:land|push|post|reply)\b",
    re.IGNORECASE,
)
# Sentence ends of an agent's answer; a single line break does not end one (hard-wrapped text), a list item does.
_SENTENCE_END = re.compile(r"[.!?;]\s+|\n\s*\n|\n\s*(?:[-*]|\d+\.)\s+")
_AGENT_ENVIRONMENT = re.compile(
    r"insufficient_quota|check your (?:plan and )?billing|billing (?:details|issue|error|problem)"
    r"|credit balance is too low|payment required|quota exceeded|usage limit reached"
    r"|hit your usage limit|usage_limit_reached|credits_depleted"
    r"|\bexceeded\s+(?:(?:your|the)\s+)?(?:\w+\s+)?quota\b"
    r"|model \S+ (?:from --model flag )?is not available|model not found",
    re.IGNORECASE,
)
_AGENT_TRANSIENT = re.compile(
    rf"{_HTTP_CODE_CONTEXT}(?:429|50[0234]|529)\b|rate.?limit|too many requests|overloaded|internal server error"
    r"|bad gateway"
    r"|service unavailable|gateway time-?out|provider\.transport|connection (?:lost|reset|refused|closed)"
    r"|econnreset|etimedout|socket hang up|temporarily unavailable"
    # A stream without finish_reason is a truncated response (opencode/OpenAI), not a model result.
    r"|stream (?:ended|closed) without (?:a )?finish[_ ]reason",
    re.IGNORECASE,
)
# The model's context window is full (Claude Code, Codex/OpenAI, opencode). A retry with the same prompt
# fails again → ``outcome``; the agent step warns that the work needs rescoping.
_AGENT_CONTEXT_EXHAUSTED = re.compile(
    r"prompt is too long|context[_ ]length[_ ]exceeded|maximum context length"
    r"|exceeds? (?:the |its )?(?:model'?s? )?context window"
    r"|context (?:window|limit) (?:exceeded|reached|exhausted|is full)|context ?overflow",
    re.IGNORECASE,
)
# Claude Code reports an exhausted usage window as "Claude AI usage limit reached|<epoch>".
_USAGE_LIMIT_RESET = re.compile(r"usage limit reached\|(\d{9,11})", re.IGNORECASE)


def is_context_exhausted(text: str) -> bool:
    """True if an agent/LLM CLI reports that its context window is exhausted."""
    return bool(text) and _AGENT_CONTEXT_EXHAUSTED.search(text) is not None


def is_github_auth_failure(text: str) -> bool:
    """True if agent output reports a rejected/expired GitHub credential (401, expired token, bad login)."""
    return bool(text) and _GITHUB_AUTH_FAILURE.search(text) is not None


def is_strong_github_auth_failure(text: str) -> bool:
    """True if a line of ``text`` is a git/gh/curl error about a rejected credential (not a quoted phrase)."""
    return bool(text) and _STRONG_GITHUB_AUTH_FAILURE.search(text) is not None


def github_auth_excerpt(text: str, limit: int) -> str:
    """At most ``limit`` characters of ``text`` that still show its GitHub auth failure; ``""`` without one.

    The excerpt starts at the failure (an error line wins over a bare phrase), so it classifies like the full text
    however much output follows."""
    strong = _STRONG_GITHUB_AUTH_FAILURE.search(text)
    match = strong or _GITHUB_AUTH_FAILURE.search(text)
    if match is None:
        return ""
    if len(text) <= limit:
        return text.rstrip()
    start = match.start()
    if strong is None:
        start = max(text.rfind("\n", 0, start) + 1, start - _GITHUB_AUTH_EXCERPT_LEAD)
    return text[start : start + limit].rstrip()


def github_auth_blocked(text: str) -> str | None:
    """The failed GitHub action (e.g. ``not pushed``) a sentence of ``text`` blames on auth; else ``None``."""
    for sentence in _SENTENCE_END.split(text):
        if is_github_auth_failure(sentence) and (marker := _GITHUB_AUTH_BLOCKED.search(sentence)):
            return marker.group(0)
    return None


def classify_agent_output(text: str) -> Failure:
    """Fallback for error texts of the agent/LLM CLIs (not controlled by us, ADR 0035 no. 3)."""
    if not text:
        return Failure(_F.UNKNOWN)
    if m := _USAGE_LIMIT_RESET.search(text):
        return Failure(_F.TRANSIENT, datetime.fromtimestamp(int(m.group(1)), UTC))
    if is_context_exhausted(text):
        return Failure(_F.OUTCOME)
    if _AGENT_SELF_RESETTING.search(text):
        return Failure(_F.TRANSIENT)
    # A git/gh/curl credential error is the code host's login (#534), not the agent's own (#543).
    if is_strong_github_auth_failure(text):
        return Failure(_F.ENVIRONMENT)
    if _AGENT_AUTH.search(text):
        return Failure(_F.AUTH)
    if _AGENT_ENVIRONMENT.search(text) or is_github_auth_failure(text):
        return Failure(_F.ENVIRONMENT)
    if _AGENT_TRANSIENT.search(text):
        return Failure(_F.TRANSIENT)
    return Failure(_F.UNKNOWN)


# A push the host refuses because the identity lacks a permission (GitHub: workflow files without `workflows`).
_GIT_WORKFLOW_REFUSAL = re.compile(
    r"refusing to allow .*? to (?:create|update)(?: or (?:create|update))? workflow "
    r"(?:['\"`](?P<quoted>[^'\"`]+)['\"`]|(?P<bare>[^'\"`\s]+))"
    r" without ['\"`]?(?P<permission>\w+)['\"`]? permission",
    re.IGNORECASE,
)
_GIT_ENVIRONMENT = re.compile(
    r"authentication failed|invalid username or (?:token|password)|bad credentials|permission denied \(publickey\)"
    r"|token\s+(?:(?:has|was|is)\s+)?(?:been\s+)?(?:expired|revoked|invalid)\b"
    r"|repository not found|could not read username|returned error: 40[13]|\b401\s+unauthorized\b"
    r"|ssl certificate problem|certificate verify failed|certificate verification|certificate has expired"
    r"|certificate is not yet valid|certificate is not trusted|self-signed certificate"
    r"|unable to get local issuer certificate|unable to verify the first certificate|host ?name mismatch"
    r"|no alternative certificate subject name matches|certificate subject name .{0,200}?does not match target host"
    r"|alert (?:unknown ca|bad certificate|certificate (?:required|expired|revoked|unknown))"
    r"|could not resolve proxy|proxy connect aborted|without ['\"`]?workflows['\"`]? permission",
    re.IGNORECASE,
)


def git_permission_refusal(text: str) -> tuple[str, str] | None:
    """``(path, permission)`` of a push the host refused for a missing permission, or ``None``.

    GitHub's workflow refusal names the workflow path and the ``workflows`` permission; the location is used for a
    readable step summary and its class is ``environment`` (ADR 0035)."""
    m = _GIT_WORKFLOW_REFUSAL.search(text or "")
    path = (m.group("quoted") or m.group("bare")) if m else None
    return (path, m.group("permission")) if m and path else None


_GIT_TRANSIENT = re.compile(
    r"could not resolve host|temporary failure in name resolution|failed to connect|connection timed out"
    r"|connection reset|operation timed out|early eof|rpc failed|remote end hung up"
    r"|gnutls_handshake\(\) failed|handshake fail(?:ed|ure)|ssl_connect:|openssl ssl_(?:connect|read|write)"
    r"|ssl_error_syscall|ssl_error_zero_return|non-properly terminated|gnutls (?:recv|send) error"
    r"|unexpected eof while reading|ssl connection time-?out|tls handshake time-?out"
    r"|returned error: (?:429|5\d\d)",
    re.IGNORECASE,
)


def classify_git_output(text: str) -> FailureKind:
    """Fallback for ``git`` stderr (exit code is almost always 128): network → ``transient``, auth → ``environment``."""
    if git_permission_refusal(text) or _GIT_ENVIRONMENT.search(text or ""):
        return _F.ENVIRONMENT
    if _GIT_TRANSIENT.search(text or ""):
        return _F.TRANSIENT
    return _F.UNKNOWN


# ---------------------------------------------------------------- Reading from step results/records
def parse_kind(value: object) -> FailureKind:
    """Value from step result/record → class; missing/unknown → ``unknown`` (legacy data, ADR 0035)."""
    try:
        return FailureKind(str(value)) if value else _F.UNKNOWN
    except ValueError:
        return _F.UNKNOWN


def parse_retry_after(value: object) -> datetime | None:
    """ISO timestamp → aware UTC datetime; invalid/missing → None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def from_result(res: Mapping[str, Any]) -> Failure:
    """Class of a step result (``failure_kind``/``retry_after``/``retry_blocked``); ``unknown`` if not given."""
    return Failure(
        parse_kind(res.get("failure_kind")),
        parse_retry_after(res.get("retry_after")),
        res.get("retry_blocked") is True,
    )


def run_failure(steps: Iterable[Mapping[str, Any]], aborted_by: int | None) -> Failure:
    """Class of the run (ADR 0035 no. 2): that of the aborting step (index ``aborted_by``), otherwise that of the
    first failed step. ``retry_after`` = latest value of *all* failed steps (even non-
    decisive ones; ADR 0035: contradictions are resolved by the maximum), only for ``transient``.
    ``retry_blocked`` is set when any failed step blocks automatic retries."""
    failed_steps = [(i, s) for i, s in enumerate(steps) if s.get("status") in FAILED_STEP_STATUSES]
    if not failed_steps:
        return Failure(_F.UNKNOWN)
    decisive = next((s for i, s in failed_steps if i == aborted_by), failed_steps[0][1])
    kind = parse_kind(decisive.get("failure_kind"))
    times = [t for _, s in failed_steps if (t := parse_retry_after(s.get("retry_after"))) is not None]
    blocked = any(s.get("retry_blocked") is True for _, s in failed_steps)
    return Failure(kind, max(times) if times else None, blocked)
