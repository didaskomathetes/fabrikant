"""Tests for PII redaction before publication (secrets.redact_pii / redact_alert_text).

Alert issues go to the (public) repository: the run log embedded in them must not carry the
operator's PII — deployment paths, local hostnames/subdomains, private IPs, usernames — next to
the credential shapes `redact_text` already masks.
"""

from __future__ import annotations

import logging

import pytest

from fabrikant import config, secrets


@pytest.mark.parametrize(
    ("text", "forbidden"),
    [
        # Deployment-layout paths (the /home username travels with the path)
        ("loading model /data/models/llama.cpp/ggml.bin", "/data/models"),
        ("cd /home/alice/serve && ./llama-server", "/home/alice"),
        ("workdir /root/.cache/fabrikant", "/root"),
        # Local / self-hosted hostnames and subdomains
        ("connect to llama.duckdns.org:8080 failed", "duckdns.org"),
        ("ping build-node.internal ... timeout", "build-node.internal"),
        ("service on web01.lan unreachable", "web01.lan"),
        ("endpoint gpu.ts.net/v1 refused", "gpu.ts.net"),
        # Bare local hostnames: `localhost`, and bare names with a port (no suffix to match on)
        ("service localhost:8080 refused", "localhost"),
        ("connect gpu01:8080 failed", "gpu01"),
        # Private / loopback / link-local addresses (IPv4 incl. CGNAT 100.64.0.0/10, IPv6 incl. ULA fc00::/7)
        ("curl http://192.168.1.50:9090/health", "192.168.1.50"),
        ("ssh operator@10.0.0.7", "10.0.0.7"),
        ("bind 127.0.0.1:8321", "127.0.0.1"),
        ("dial [fe80::1]:443", "fe80::1"),
        ("addr ::1 port 80", "::1"),
        ("dial fd12:3456:789a::1 port 443", "fd12:3456:789a::1"),
        ("tunnel 100.64.5.6 flapping", "100.64.5.6"),
        # Email addresses (usernames) — the domain may also be a bare hostname
        ("mail ops@example.com about it", "ops@example.com"),
        ("ssh alice@gpu01 refused", "alice"),
        ("mail alice@localhost now", "alice"),
        # Deployment paths inside URLs (after host:port)
        ("open http://host:8080/home/alice", "/home/alice"),
    ],
)
def test_pii_redacted(text: str, forbidden: str) -> None:
    out = secrets.redact_pii(text)
    assert forbidden not in out
    assert secrets.REDACTED in out


@pytest.mark.parametrize(
    "text",
    [
        "step build failed: exit 1 (tests/test_x.py)",  # relative path
        "see https://github.com/didaskomathetes/fabrikant for details",  # public host
        "upstream 8.8.8.8 reachable",  # public IP
        "172.32.0.1 is public, not RFC1918",  # 172.32.x is NOT private
        "100.128.0.1 is public, outside the CGNAT range",  # 100.128.x is NOT 100.64.0.0/10
        "version 1.2.3.4 reported",  # dotted version, not a private IP
        "run started at 10:30 sharp",  # time, not a bare host:port
        "redirected to /dev/null",  # standard system dir stays
    ],
)
def test_pii_keeps_harmless_text(text: str) -> None:
    assert secrets.redact_pii(text) == text


def test_alert_text_combines_secrets_pii_and_custom_patterns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.REDACT_PATTERNS_ENV, r"acme-corp\.test|node-7\b")
    out = secrets.redact_alert_text("token=abc12345 from /data/models on node-7 (acme-corp.test)")
    assert "abc12345" not in out
    assert "/data/models" not in out
    assert "node-7" not in out
    assert "acme-corp.test" not in out


def test_alert_text_custom_patterns_semicolon_separated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.REDACT_PATTERNS_ENV, "llama\\.corp;rack-42")
    out = secrets.redact_alert_text("llama.corp and rack-42 failed")
    assert "llama.corp" not in out and "rack-42" not in out


def test_alert_text_invalid_custom_pattern_skipped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An invalid regex must not break the alert: skipped with a warning, the rest still redacts."""
    monkeypatch.setenv(config.REDACT_PATTERNS_ENV, "[unclosed\nllama\\.corp")
    with caplog.at_level(logging.WARNING, logger="fabrikant.secrets"):
        out = secrets.redact_alert_text("llama.corp failed")
    assert "llama.corp" not in out
    assert config.REDACT_PATTERNS_ENV in caplog.text


def test_alert_text_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """ALERT_LOG_REDACTION=False switches the whole scrub (incl. PII and custom patterns) off."""
    monkeypatch.setattr(config, "ALERT_LOG_REDACTION", False)
    text = "token=abc12345 /home/alice llama.duckdns.org"
    assert secrets.redact_alert_text(text) == text


def test_alert_text_is_idempotent_and_caches_patterns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same env value → patterns compiled once (cache keyed by the raw value)."""
    monkeypatch.setenv(config.REDACT_PATTERNS_ENV, "rack-42")
    secrets._extra_patterns()
    first = secrets._extra_patterns()
    assert first is secrets._extra_patterns()
    monkeypatch.setenv(config.REDACT_PATTERNS_ENV, "rack-43")
    assert secrets._extra_patterns() is not first
