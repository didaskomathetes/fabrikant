"""Tests for the pattern-based redaction (secrets.redact_text / redact_alert_text)."""

from __future__ import annotations

import base64
import logging

import pytest

from fabrikant import secrets

# Synthetic Bedrock keys of the verified shapes (never real keys).
BEDROCK_LONG_TERM = "ABSK" + base64.b64encode(bytes(range(96))).decode("ascii")  # 4 + 128 = 132 chars
BEDROCK_LONG_TERM_SHORT = "ABSK" + base64.b64encode(bytes(range(12))).decode("ascii")  # 4 + 16 = 20 chars
BEDROCK_LONG_TERM_PADDED = "ABSK" + base64.b64encode(bytes(range(95))).decode("ascii")  # ends with "="
BEDROCK_LONG_TERM_URLSAFE = "ABSK" + base64.urlsafe_b64encode(bytes(range(96))).decode("ascii")
BEDROCK_SHORT_TERM = "bedrock-api-key-" + base64.b64encode(
    b"bedrock.amazonaws.com/?Action=CallWithBearerToken&X-Amz-Algorithm=AWS4-HMAC-SHA256&Version=1"
).decode("ascii")
# Standard base64 payload containing both "+" and "/" (the SigV4 presigned URL encodes to the standard alphabet).
BEDROCK_SHORT_TERM_FULL_ALPHABET = "bedrock-api-key-" + base64.b64encode(
    b"\xfb\xff" + b"bedrock.amazonaws.com/?Action=CallWithBearerToken&X-Amz-Algorithm=AWS4-HMAC-SHA256&Version=1"
).decode("ascii")
BEDROCK_SHORT_TERM_URLSAFE = "bedrock-api-key-" + base64.urlsafe_b64encode(
    b"\xfb\xff" + b"bedrock.amazonaws.com/?Action=CallWithBearerToken&X-Amz-Algorithm=AWS4-HMAC-SHA256&Version=1"
).decode("ascii")


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ("Authorization: Bearer abcDEF123456.tokenvalue", "abcDEF123456.tokenvalue"),
        ("aws key AKIAIOSFODNN7EXAMPLE used", "AKIAIOSFODNN7EXAMPLE"),
        ("key sk-abcdefghijklmnopqrstuvwx", "sk-abcdefghijklmnopqrstuvwx"),
        ("token ghp_abcdefghijklmnopqrstuvwxyz0123", "ghp_abcdefghijklmnopqrstuvwxyz0123"),
        (f"bedrock long-term key {BEDROCK_LONG_TERM} leaked", BEDROCK_LONG_TERM),
        (f"bedrock short long-term key {BEDROCK_LONG_TERM_SHORT} leaked", BEDROCK_LONG_TERM_SHORT),
        (f"bedrock padded long-term key {BEDROCK_LONG_TERM_PADDED} leaked", BEDROCK_LONG_TERM_PADDED),
        (f"bedrock urlsafe long-term key {BEDROCK_LONG_TERM_URLSAFE} leaked", BEDROCK_LONG_TERM_URLSAFE),
        (f"bedrock short-term key {BEDROCK_SHORT_TERM} leaked", BEDROCK_SHORT_TERM),
        (
            f"bedrock short-term key {BEDROCK_SHORT_TERM_FULL_ALPHABET} leaked",
            BEDROCK_SHORT_TERM_FULL_ALPHABET,
        ),
        (f"bedrock urlsafe short-term key {BEDROCK_SHORT_TERM_URLSAFE} leaked", BEDROCK_SHORT_TERM_URLSAFE),
        ("api_key=hunter2hunter2", "hunter2hunter2"),
        ("key=supersecret", "supersecret"),
        ('token="abc,def;ghi"', "abc,def;ghi"),
        ('{"access_token": "zzz-secret-zzz"}', "zzz-secret-zzz"),
        ("PASSWORD: s3cret", "s3cret"),
    ],
)
def test_redact_patterns(line: str, secret: str) -> None:
    out = secrets.redact_text(line)
    assert secret not in out
    assert "[REDACTED]" in out


@pytest.mark.parametrize(
    "key",
    [
        BEDROCK_LONG_TERM,
        BEDROCK_LONG_TERM_SHORT,
        BEDROCK_LONG_TERM_PADDED,
        BEDROCK_LONG_TERM_URLSAFE,
        BEDROCK_SHORT_TERM,
        BEDROCK_SHORT_TERM_FULL_ALPHABET,
        BEDROCK_SHORT_TERM_URLSAFE,
    ],
)
def test_bedrock_keys_are_masked_in_alerts_and_flagged_as_secret_shapes(key: str) -> None:
    assert key not in secrets.redact_alert_text(f"output contained {key} in the log")
    assert "Bedrock API key" in secrets.secret_shapes(f"reviewed subject holds {key}")


@pytest.mark.parametrize(
    "text",
    [
        "ABSK" + "A" * 15,  # too short for a long-term key
        "bedrock-api-key-" + "A" * 7,  # too short for a short-term key
        "bedrock-api-key-abc def",  # non-base64 payload
    ],
)
def test_bedrock_lookalikes_stay(text: str) -> None:
    assert secrets.redact_text(text) == text
    assert not secrets.secret_shapes(text)


def test_redact_private_key_block() -> None:
    text = "before\\n-----BEGIN RSA PRIVATE KEY-----\\nMIIabc\\ndef\\n-----END RSA PRIVATE KEY-----\\nafter".replace(
        "\\n", "\n"
    )
    out = secrets.redact_text(text)
    assert "MIIabc" not in out
    assert out.startswith("before") and out.endswith("after")


def test_redact_private_key_truncated() -> None:
    out = secrets.redact_text("x\n-----BEGIN PRIVATE KEY-----\nMIIabc")
    assert "MIIabc" not in out


def test_redact_keeps_harmless_text() -> None:
    text = "step build failed: exit 1 (tests/test_x.py)"
    assert secrets.redact_text(text) == text


_LONG_TOKEN = "qkcegjzcfn83x2vd01lmwp9kruhbtsypzvdx"  # 36-char base64-like run with digits
_SHA1 = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"  # exactly 40 lowercase hex chars


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        # Bare long tokens with no known prefix and no registered secret value: default-deny in the
        # published (alert) text (issue #321)
        (f"token payload {_LONG_TOKEN} seen in log", _LONG_TOKEN),
        ("hex key 0123456789abcdef0123456789ABCDEF sent", "0123456789abcdef0123456789ABCDEF"),
        (f"weird {_SHA1}c9 run", _SHA1 + "c9"),  # 42 lowercase hex — not exactly 40/64, so a token
    ],
)
def test_alert_text_redacts_long_bare_token(line: str, secret: str) -> None:
    out = secrets.redact_alert_text(line)
    assert secret not in out
    assert "[REDACTED]" in out


@pytest.mark.parametrize(
    "text",
    [
        f"fixed in commit {_SHA1}",  # exactly 40 lowercase hex = commit SHA, stays
        "object " + "deadbeef" * 8 + " verified",  # exactly 64 lowercase hex = SHA-256, stays
        "the lowercasewordwithoutanydigitsoruppercasestays is long",  # all-lowercase run = a word
        "short abc123XYZ stays",  # under the 32-char bound
    ],
)
def test_alert_text_keeps_long_lookalikes(text: str) -> None:
    assert secrets.redact_alert_text(text) == text


def test_redact_text_does_not_eat_run_ids_or_links() -> None:
    """The long-token pattern is alert-scoped: `redact_text` (MCP/decision payloads) must leave
    run IDs and decision links alone — masking them there breaks those tools."""
    text = "run 20261211T021458Z-011fa9ee093a471bb21f28027d8be47b-t at http://h:8321/#/requests/dr_b19fdf6e9dd82581d0927e12"
    assert secrets.redact_text(text) == text


def test_alert_text_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secrets.config, "ALERT_LOG_REDACTION", False)
    assert secrets.redact_alert_text("token=abc12345") == "token=abc12345"


def test_alert_text_failsafe(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    secret_text = "token=abc12345"

    def _boom(text: str) -> str:
        raise ValueError(f"broken: {text}")

    monkeypatch.setattr(secrets, "redact_text", _boom)
    with caplog.at_level(logging.WARNING, logger="fabrikant.secrets"):
        out = secrets.redact_alert_text(secret_text)
    assert out == secrets.t("secrets.alert_text_withheld")
    assert "abc12345" not in out
    assert secrets.t("secrets.alert_text_redaction_failed") in caplog.text
    assert "abc12345" not in caplog.text
