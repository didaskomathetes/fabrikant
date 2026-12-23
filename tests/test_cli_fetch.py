"""CLI tests for ``fabrikant fetch`` (ADR 0060): settings, rendering and error handling."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fabrikant import cli, fetch, specs


def _args(**kw):
    base = {
        "url": "https://example.com/page",
        "approved_domains": "example.com",
        "approved_urls": "https://example.com/page",
        "out": None,
        "ledger": None,
        "spec": None,
        "loop": None,
        "detectors": None,
        "json": False,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _result(*, status="clean", reason=None, source_path=None, findings=()):
    return SimpleNamespace(
        url="https://example.com/page",
        status=status,
        reason=reason,
        content_type="text/html",
        fetched_at="2026-01-01T00:00:00Z",
        source_path=source_path,
        findings=list(findings),
    )


def _patch_fetcher(monkeypatch, result):
    captured = {}

    class FakeFetcher:
        def __init__(self, **kwargs):
            captured["init"] = kwargs

        def fetch(self, url, requested_by):
            captured["fetch"] = (url, requested_by)
            return result

    monkeypatch.setattr(fetch, "Fetcher", FakeFetcher)
    return captured


def test_cmd_fetch_plain_with_spec_profile_findings_and_quarantine(monkeypatch, capsys):
    detectors = object()
    monkeypatch.setattr(fetch, "build_detectors", lambda names: detectors)
    monkeypatch.setattr(specs, "load_spec_raw", lambda path: {"loaded": str(path)})
    monkeypatch.setattr(
        fetch,
        "resolve_profiles",
        lambda spec, loop: [SimpleNamespace(name="web"), SimpleNamespace(name="research")],
    )
    monkeypatch.setattr(fetch, "fetcher_config_for", lambda profs: {"approved_domains": ["a.org", "example.com"]})
    finding = SimpleNamespace(rule="injection", severity="high", snippet="ignore previous")
    result = _result(
        status="quarantined",
        reason="injection detected",
        source_path=Path("/tmp/source.md"),
        findings=[finding],
    )
    captured = _patch_fetcher(monkeypatch, result)

    args = _args(spec="spec.yaml", detectors=" regex , ", approved_domains="example.com, b.org")
    with pytest.raises(SystemExit) as e:
        cli.cmd_fetch(args)

    assert e.value.code == 1
    init = captured["init"]
    assert init["approved_domains"] == ["example.com", "b.org", "a.org"]
    assert init["approved_urls"] == ["https://example.com/page"]
    assert init["detectors"] is detectors
    assert captured["fetch"][0] == "https://example.com/page"
    out = capsys.readouterr().out
    assert "QUARANTINED" in out
    assert "loop=relay profile=['web', 'research']" in out
    assert "reason: injection detected" in out
    assert "findings: 1" in out
    assert "high" in out and "injection: ignore previous" in out
    assert "-> /tmp/source.md" in out


def test_cmd_fetch_json_is_clean_and_uses_given_loop(monkeypatch, capsys):
    names_seen = []
    monkeypatch.setattr(fetch, "build_detectors", lambda names: names_seen.append(names))
    monkeypatch.setattr(specs, "load_spec_raw", lambda path: {})
    monkeypatch.setattr(fetch, "resolve_profiles", lambda spec, loop: [SimpleNamespace(name=loop)])
    monkeypatch.setattr(fetch, "fetcher_config_for", lambda profs: {"approved_domains": ["b.org"]})
    findings = [SimpleNamespace(rule="xss", severity="low", snippet="<script>")]
    result = _result(status="clean", findings=findings, source_path=Path("/tmp/out.md"))
    _patch_fetcher(monkeypatch, result)

    args = _args(spec="spec.yaml", loop="custom", detectors="regex,", json=True)
    with pytest.raises(SystemExit) as e:
        cli.cmd_fetch(args)

    assert e.value.code == 0
    assert names_seen == [["regex"]]
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "clean"
    assert payload["source_path"] == "/tmp/out.md"
    assert payload["findings"] == [{"rule": "xss", "severity": "low", "snippet": "<script>"}]


def test_cmd_fetch_json_without_findings_or_source(monkeypatch, capsys):
    monkeypatch.setattr(fetch, "build_detectors", lambda names: names)
    _patch_fetcher(monkeypatch, _result())

    with pytest.raises(SystemExit) as e:
        cli.cmd_fetch(_args(json=True))

    assert e.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["reason"] is None and payload["findings"] == []


def test_cmd_fetch_detector_error_is_reported(monkeypatch, capsys):
    def boom(names):
        raise ValueError("unknown detector")

    monkeypatch.setattr(fetch, "build_detectors", boom)
    with pytest.raises(SystemExit) as e:
        cli.cmd_fetch(_args())

    assert e.value.code == 1
    assert "unknown detector" in capsys.readouterr().out
