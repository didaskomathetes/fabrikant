"""Secret masking for logs & run records (env + env files + spec env, including passwords inside URL values)."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from . import config
from .i18n import t

log = logging.getLogger("fabrikant.secrets")

_SECRET_NAME_RE = re.compile(r"(TOKEN|KEY|SECRET|PASS|CREDENTIAL)", re.I)
_EXTRA_SECRET_FILES = [
    config.FABRIKANT_HOME / config.ENV_FILE_NAME,
    Path(os.environ.get("FABRIKANT_ENV_FILE", config.DEFAULT_ENV_FILE)),
]
# Shorter values are not masked (otherwise the masking would hit arbitrary short words in the log).
MIN_SECRET_LEN = 8
# Credentials inside URL values (database, proxy), whatever the variable is called. The password runs up to the
# last "@", so that unescaped "/", "#", "?" or "@" in it don't cut it short. A host with a port ("host:8080/a@b",
# "[::1]:80") is not user and password.
_URL_PASSWORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/@:?#\[]*:(?!\d{1,5}(?:[/?#]|$))(.*)@[^@]*$")
_URL_QUERY_PASSWORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://.*?[?&](?:ssl)?password=([^&#]+)")
_extra_secrets_cache: list[str] | None = None
_env_lock = threading.Lock()
_runtime_secrets: list[str] = []  # spec env values, registered per run
_sources: list[Callable[[], list[str]]] = []  # further secret sources (e.g. UI connections)


def register_secret(value: str) -> None:
    """Mask a secret value that only becomes known at runtime (e.g. a freshly read role token)."""
    with _env_lock:
        if len(value) >= MIN_SECRET_LEN and value not in _runtime_secrets:
            _runtime_secrets.append(value)


def unregister_secret(value: str) -> None:
    """Stop masking a value registered with :func:`register_secret` (a short-lived credential that was revoked)."""
    with _env_lock, contextlib.suppress(ValueError):
        _runtime_secrets.remove(value)


def register_source(source: Callable[[], list[str]]) -> None:
    """Register an additional source for secret values (idempotent)."""
    if source not in _sources:
        _sources.append(source)


def _secret_values(name: str, value: str) -> list[str]:
    """What to mask of the variable ``name=value``: the whole value if the name says it is a secret, and the
    password of a URL value, as written and percent-decoded."""
    found = [value] if _SECRET_NAME_RE.search(name) else []
    for pattern in (_URL_PASSWORD_RE, _URL_QUERY_PASSWORD_RE):
        if match := pattern.search(value):
            found += [match.group(1), unquote(match.group(1))]
    return [v for v in dict.fromkeys(found) if len(v) >= MIN_SECRET_LEN]


def _scan_environ() -> list[str]:
    """Read secret values from os.environ (iterates the environment — call only at quiet moments)."""
    return [secret for k, v in os.environ.items() for secret in _secret_values(k, v)]


_env_secrets: list[str] = _scan_environ()  # Snapshot at import (process start, still single-threaded)


def refresh_env_secrets() -> None:
    """Explicitly re-read the env snapshot (e.g. after deliberately setting a secret in os.environ).

    Do not call in the hot path: iterating over os.environ is not thread-safe against
    parallel putenv/setenv calls of other threads.
    """
    global _env_secrets
    snapshot = _scan_environ()
    with _env_lock:
        _env_secrets = snapshot


def _cached_secrets() -> list[str]:
    """Whole secret values known without store I/O: env snapshot, env files (read once), spec env.
    Never consults the registered sources (which may query a store).

    Deliberately does NOT iterate os.environ (segfault hazard with parallel setenv, issue #13).
    """
    global _extra_secrets_cache
    vals = list(_env_secrets)
    if _extra_secrets_cache is None:
        _extra_secrets_cache = []
        for f in _EXTRA_SECRET_FILES:
            try:
                for line in f.read_text().splitlines():
                    m = re.match(r'^\s*([A-Z0-9_]+)=["\']?([^"\']+)', line)
                    if m:
                        _extra_secrets_cache.extend(_secret_values(m.group(1), m.group(2).strip()))
            except Exception:  # nosec B110 # best-effort: optional failure ignored
                pass
    vals.extend(_extra_secrets_cache)
    vals.extend(_runtime_secrets)
    return vals


def _url_passwords(values: list[str]) -> list[str]:
    """Passwords inside URL values, masked on their own besides the whole value."""
    return [password for value in values for password in _secret_values("", value)]


#: The values of the registered sources as last queried: the store-free :func:`redact_cached`
#: masks them too. The composition root primes the snapshot once at startup
#: (:func:`refresh_source_snapshot`), and connection changes refresh it; a value added by another
#: process between two refreshes is only masked after the next refresh or full :func:`_redact`.
#: Log formatting itself never queries the sources.
_source_snapshot: list[str] = []


def refresh_source_snapshot() -> list[str]:
    """Query the registered sources and replace the snapshot used by :func:`redact_cached`.

    Call at the composition root (server/scheduler start) and on connection changes — never on the
    log-formatting path, since a store may log while it opens or migrates."""
    global _source_snapshot
    registered = [value for source in _sources for value in source()]
    with _env_lock:
        _source_snapshot = registered
    return registered


def _ordered_secrets(cached: list[str], source_values: list[str]) -> list[str]:
    """All whole values first (cached env/extra/runtime, then sources), then derived URL passwords.

    Whole values win over a password that is a substring of a longer secret (e.g. a runtime URL
    password inside a longer source connection secret)."""
    return cached + source_values + _url_passwords(list(_runtime_secrets) + source_values)


def _secrets() -> list[str]:
    """Secret values for log/record masking: :func:`_cached_secrets` plus the registered sources
    (whose values are kept as the snapshot for :func:`redact_cached`)."""
    return _ordered_secrets(_cached_secrets(), refresh_source_snapshot())


REDACTED = "[REDACTED]"


def _replace_one(s: str, value: str) -> str:
    """``s`` with every non-overlapping occurrence of ``value`` replaced by :data:`REDACTED`."""
    if not value or value not in s:
        return s
    parts: list[str] = []
    start = 0
    i = 0
    step = len(value)
    while i + step <= len(s):
        if s.startswith(value, i):
            parts.append(s[start:i])
            parts.append(REDACTED)
            i += step
            start = i
        else:
            i += 1
    parts.append(s[start:])
    return "".join(parts)


def _redact_values(s: str, values: list[str]) -> str:
    """``s`` with every occurrence of each of ``values`` replaced by :data:`REDACTED`.

    This is the sanitizer boundary: the result is rebuilt from slices of ``s`` and the mask
    constant, so the matched values only drive the matching and never flow into the output."""
    for value in values:
        s = _replace_one(s, value)
    return s


def _redact(s: str) -> str:
    """``s`` with every known secret value (all sources) redacted."""
    return _redact_values(s, _secrets())


def redact_cached(s: str) -> str:
    """``s`` with every known secret value redacted — :func:`_cached_secrets` plus the last snapshot
    of the registered sources — and known token shapes (:func:`redact_text`) masked, without querying
    the sources. No store I/O, so it is safe inside a logging handler (a store may log mid-migration;
    ADR 0091 decision 6)."""
    return redact_text(_redact_values(s, _ordered_secrets(_cached_secrets(), list(_source_snapshot))))


# Known API-key prefixes (OpenAI/Anthropic sk-, GitHub, Slack, fabrikant's own API tokens fbk_): masked in text and
# refused in a reviewed subject.
_API_KEY_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|fbk_[A-Za-z0-9_-]{32,})"
)
# Amazon Bedrock API keys (bearer tokens, `AWS_BEARER_TOKEN_BEDROCK`): long-term IAM-user keys start with
# `ABSK` followed by base64, as documented in the AWS Bedrock User Guide ("API keys",
# https://docs.aws.amazon.com/bedrock/latest/userguide/api-keys.html); short-term keys are
# `bedrock-api-key-` + standard base64 of a SigV4-presigned URL. The short-term shape is verified against
# the AWS SDK Bedrock token generator (`aws-bedrock-token-generator` 1.1.0,
# https://pypi.org/project/aws-bedrock-token-generator/1.1.0/, `token_generator.py`:
# `AUTH_PREFIX = "bedrock-api-key-"` and `base64.b64encode(presigned_url.encode("utf-8"))` of the
# presigned `bedrock.amazonaws.com/` URL with `Action=CallWithBearerToken` and `&Version=1` appended).
# The long-term key length is not fixed here: mask any `ABSK` + base64 run of at least 16 characters, so a
# shorter key is still masked as a whole. The SDK encodes with standard base64 (`+/`); accept the URL-safe
# alphabet (`-_`) as well so a key that went through a URL-safe encoder is still masked as a whole, not cut
# at the first `-`/`_`.
_BEDROCK_API_KEY_RE = re.compile(
    r"(?:\bABSK[A-Za-z0-9+/_-]{16,}={0,2}(?![A-Za-z0-9+/_=-])"
    r"|\bbedrock-api-key-[A-Za-z0-9+/_-]{8,}={0,2}(?![A-Za-z0-9+/_=-]))"
)
# Pattern-based redaction for free text (e.g. alert `log_tail`); complements the
# value-based `_redact`. Order matters: private-key blocks first.
_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Private-key block (also truncated: without END line until end of text)
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
        REDACTED,
    ),
    # Bearer tokens (Authorization header or similar)
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1" + REDACTED),
    # AWS-Access-Key-IDs
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    (_BEDROCK_API_KEY_RE, REDACTED),
    (_API_KEY_RE, REDACTED),
    # Credentials embedded in URLs: scheme://user:password@host
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s/:@]+:)[^\s/@]+(@)", re.I), r"\1" + REDACTED + r"\2"),
    # Generic assignments: key=…, "token": "…", password: …
    (
        re.compile(
            r"(?i)(\b[\w.-]*(?:api[_-]?key|key|secret|token|passw(?:or)?d|pwd|credential|access[_-]?key|auth)[\w.-]*"
            r"[\"']?\s*[=:]\s*)(?:[\"'][^\"']*[\"']|[^\s\"',;&]+)"
        ),
        r"\1" + REDACTED,
    ),
)


# Long opaque tokens with no known prefix (base64/base64url/hex): default-deny for token shapes
# that no secret value list knows. A run of ≥ 32 alphabet chars with at least one digit or
# uppercase — random keys/tokens; an all-lowercase run is a word. Commit SHAs (exactly 40/64
# lowercase hex chars) stay: logs are full of them and they carry no secret value.
# Applied only to published text (`redact_alert_text`), NOT in `redact_text`/`redact_for_agent`:
# run IDs, decision IDs and URL path segments are long digit-bearing runs too, and masking them
# out of MCP/decision payloads breaks those tools. In a public alert the over-redaction is
# acceptable (ADR 0026: mask too much rather than too little).
_ALERT_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9+/=_-])(?!(?:[0-9a-f]{40}|[0-9a-f]{64})(?![0-9a-f]))"
    r"(?=[A-Za-z0-9+/=_-]*[0-9A-Z])[A-Za-z0-9+/=_-]{32,}(?![A-Za-z0-9+/=_-])"
)


# Literal credentials in text that is to be published (ADR proposal 0078: a reviewed subject is refused, not
# masked). Narrower than _REDACT_PATTERNS: a reference such as `${{ secrets.TOKEN }}` or `$TOKEN` is no secret.
_SECRET_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Bedrock API key", _BEDROCK_API_KEY_RE),
    ("API token", _API_KEY_RE),
    ("bearer token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("URL credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@$]+:[^\s/@${}]{4,}@", re.I)),
)


def secret_shapes(text: str) -> list[str]:
    """What looks like a credential in ``text``: a known secret value of this process or a literal of a known
    shape (private key, AWS key, Bedrock API key, API token, bearer token, password in a URL). Empty = nothing found."""
    found = ["known secret value"] if _redact(text) != text else []
    found += [name for name, pattern in _SECRET_SHAPES if pattern.search(text)]
    return found


def redact_text(text: str) -> str:
    """Masks typical secret patterns (bearer, API/AWS/Bedrock keys, private-key blocks,
    key=/token= assignments) in free text with `[REDACTED]`. May produce
    false positives (better to mask too much than too little)."""
    for pat, repl in _REDACT_PATTERNS:
        text = pat.sub(repl, text)
    return text


# PII scrubbing for text that gets published (alert issues are public by default): deployment-layout
# paths, local/self-hosted hostnames, private addresses and email addresses/usernames — the operator's
# own identity, next to the credential shapes of `redact_text` (which stay default-deny).
# Order matters: email runs before the IP/host patterns (they would split `user@10.0.0.7` apart), and
# the IPv6 pattern runs before the bare-hostname heuristic (it would cut `fd12:3456:…` at the colon).
_PII_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Email addresses / usernames — before the IP patterns, so `user@10.0.0.7` goes as a whole; the
    # domain may also be a bare hostname (`alice@gpu01`), so the username travels no further.
    re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9\-]+)*\b"),
    # Hostnames under a local/self-hosted suffix (e.g. a self-hosted LLM endpoint under *.duckdns.org,
    # Tailscale MagicDNS, router-internal names) and `localhost`. Bare hostnames without a port and
    # without such a suffix are not recognizable as hostnames — add them via FABRIKANT_REDACT_PATTERNS.
    re.compile(
        r"\b(?:localhost|[\w-]+(?:\.[\w-]+)*\.(?:local|lan|internal|home\.arpa|ts\.net|duckdns\.org|dyndns\.org"
        r"|no-ip\.(?:org|net)|ddns\.net|hopto\.org|sytes\.net|zapto\.org))\b",
        re.I,
    ),
    # Private, loopback, link-local and CGNAT (100.64.0.0/10) IPv4 — the operator's infrastructure;
    # public IPs are not PII here.
    re.compile(
        r"\b(?:10(?:\.\d{1,3}){3}|127(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])"
        r"(?:\.\d{1,3}){2}|169\.254(?:\.\d{1,3}){2}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2})\b"
    ),
    # IPv6 loopback, link-local (with optional zone id) and unique-local addresses (fc00::/7 —
    # first hextet fc00–fdff). Runs before the bare-hostname heuristic: `fd12:3456:…` would
    # otherwise be cut apart at the first colon.
    re.compile(r"(?i)(?:::1\b|fe80:[0-9a-f:]*(?:%\w+)?|f[cd][0-9a-f]{2}(?::[0-9a-f]*){2,}(?:%\w+)?)"),
    # Bare hostnames used with a port (e.g. `gpu01:8080`): no suffix to match on, but a port follows.
    # The name must contain a letter, so times and versions (`10:30`, `1.2:3`) stay.
    re.compile(r"\b(?=[\w.-]*[A-Za-z])[\w-]+(?:\.[\w-]+)*:\d{2,5}\b"),
    # Absolute paths under deployment-layout roots (e.g. /data/…, /home/<user>/… — the username travels
    # with the path), also inside URLs (`http://host:8080/home/alice`). Standard system dirs (/dev,
    # /proc, /bin, …) are left alone: no PII value, and e.g. `/dev/null` is everywhere.
    re.compile(r"/(?:home|root|data|mnt|opt|srv|var|etc|usr|tmp|run|media)(?:/[\w.+\-@]+)+"),
)


def redact_pii(text: str) -> str:
    """Masks personally identifiable / infrastructure data in free text with `[REDACTED]`: email
    addresses and usernames (`user@host`), absolute paths under deployment roots (``/data/…``,
    ``/home/<user>/…`` — also inside URLs), local hostnames (``localhost``, bare names with a port
    like ``gpu01:8080``, names under a local/self-hosted suffix like ``*.duckdns.org``, ``*.ts.net``,
    ``*.internal``, …) and private/loopback/link-local/CGNAT addresses (IPv4 incl. ``100.64.0.0/10``,
    IPv6 incl. unique-local ``fc00::/7``). Bare hostnames without port/suffix are not recognizable —
    add them via ``FABRIKANT_REDACT_PATTERNS``. Complements :func:`redact_text` (credentials); used
    before text is published (alerts)."""
    for pat in _PII_PATTERNS:
        text = pat.sub(REDACTED, text)
    return text


_extra_patterns_cache: tuple[str, tuple[re.Pattern[str], ...]] | None = None


def _extra_patterns() -> tuple[re.Pattern[str], ...]:
    """Operator-defined redaction patterns from ``config.REDACT_PATTERNS_ENV`` (one regex per line, or
    ``;``-separated), compiled; an invalid pattern is skipped with a warning. Cached per raw value so
    the env is not re-parsed (and the warning not re-emitted) on every alert."""
    global _extra_patterns_cache
    raw = os.environ.get(config.REDACT_PATTERNS_ENV, "")
    if _extra_patterns_cache is not None and _extra_patterns_cache[0] == raw:
        return _extra_patterns_cache[1]
    patterns = []
    for entry in re.split(r"[\n;]+", raw):
        entry = entry.strip()
        if not entry:
            continue
        try:
            patterns.append(re.compile(entry))
        except re.error:
            log.warning(t("secrets.invalid_redact_pattern", pattern=entry, env=config.REDACT_PATTERNS_ENV))
    _extra_patterns_cache = (raw, tuple(patterns))
    return _extra_patterns_cache[1]


def redact_alert_text(text: str) -> str:
    """Scrub text before it is published with an alert (issue body/title, slack, webhook): secret
    patterns (:func:`redact_text`), long bare base64/hex tokens (:data:`_ALERT_TOKEN_RE` —
    default-deny for token shapes no secret value list knows), PII (:func:`redact_pii`) and
    operator patterns (``FABRIKANT_REDACT_PATTERNS``, e.g. the operator's own subdomains).
    Controlled via ``config.ALERT_LOG_REDACTION``. Fail-safe (ADR 0026): all-or-nothing — on a
    redaction error a short fixed text is returned instead of the original (+ warning without the
    text), so an alert is never lost and no unredacted text is published."""
    if not config.ALERT_LOG_REDACTION:
        return text
    try:
        scrubbed = redact_text(text)
        scrubbed = _ALERT_TOKEN_RE.sub(REDACTED, scrubbed)
        scrubbed = redact_pii(scrubbed)
        for pat in _extra_patterns():
            scrubbed = pat.sub(REDACTED, scrubbed)
        return scrubbed
    except Exception as e:
        log.warning("%s (%s)", t("secrets.alert_text_redaction_failed"), type(e).__name__)
        return t("secrets.alert_text_withheld")


# Key-based masking of structured data (specs shown to agents/UI): values of secret-looking keys.
MASKED_VALUE = "***redacted***"
_SECRET_KEY_RE = re.compile(r"token|secret|passw|api[_-]?key|credential|authorization|private[_-]?key", re.I)
# Short names that are secrets only as a whole key (a substring match would hit ``monkey``, ``author``).
_SECRET_EXACT_KEY_RE = re.compile(r"(?:key|auth|bearer|pat|dsn|pwd)", re.I)
# Token *counts and limits* (max_tokens, token_budget, ...) are not secrets; masking them would
# hide ordinary settings from agents and, on a round trip, overwrite them with the mask. The
# optional prefix may not itself contain a secret word (``secret_max_tokens`` stays masked), and
# the bare singular ``input_token`` / ``output_token`` forms can be credentials, so only plural counts.
_NOT_SECRET_KEY_RE = re.compile(
    r"^(?!.*(?:secret|passw|credential|api[_-]?key|authorization|private[_-]?key))"
    r"(?:\w*[_-])?(?:(?:max|min|num|n|total)[_-]?tokens?"
    r"|(?:prompt|completion|input|output|read|write|reasoning)[_-]?tokens)$"
    r"|^tokens?[_-](?:budget|limit|count|used|usage|ttl|max|min|in|out)$",
    re.I,
)


def is_secret_key(key: object) -> bool:
    """Whether the value stored under ``key`` should be masked."""
    name = str(key)
    if _SECRET_EXACT_KEY_RE.fullmatch(name):
        return True
    return bool(_SECRET_KEY_RE.search(name)) and not _NOT_SECRET_KEY_RE.match(name)


#: The one container key of token counts (``tokens: {input, output, cache_read, ...}``, per model call).
_TOKEN_COUNTS_KEY = "tokens"  # nosec B105 # dict key, not a secret


def _is_token_counts(key: object, value: Any) -> bool:
    """Whether ``key: value`` is a map of token *counts* (numbers only), not a credential."""
    return (
        str(key).lower() == _TOKEN_COUNTS_KEY
        and isinstance(value, dict)
        and all(isinstance(v, int | float) and not isinstance(v, bool) for v in value.values())
    )


def redact_secret_keys(obj: Any) -> Any:
    """Recursively mask values of secret-looking keys (token, password, api key, ...).

    A matching key masks its *entire* value (any type), so a secret held as a list or
    nested dict (e.g. ``api_keys: [...]``, ``credentials: {user, pass}``) is not returned
    verbatim. Exception: ``tokens`` holding only numbers is a token-count map and is kept.
    """
    if isinstance(obj, dict):
        return {
            k: MASKED_VALUE if is_secret_key(k) and not _is_token_counts(k, v) else redact_secret_keys(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [redact_secret_keys(v) for v in obj]
    return obj


def redact_for_agent(obj: Any) -> Any:
    """Like :func:`redact_secret_keys`, and additionally scrub secret patterns and known secret
    values out of every string (``DB_URL=postgres://u:p@h``, ``--token abc`` in free text).

    For anything handed to an MCP client: key names alone miss secrets under innocuous keys.
    """
    if isinstance(obj, dict):
        return {k: MASKED_VALUE if is_secret_key(k) else redact_for_agent(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_for_agent(v) for v in obj]
    if isinstance(obj, str):
        return _redact(redact_text(obj))
    return obj


def contains_masked_value(obj: Any) -> bool:
    """Whether ``obj`` holds the mask anywhere (a redacted value echoed back by an agent)."""
    if isinstance(obj, dict):
        return any(contains_masked_value(v) for v in obj.values())
    if isinstance(obj, list):
        return any(contains_masked_value(v) for v in obj)
    return obj == MASKED_VALUE
