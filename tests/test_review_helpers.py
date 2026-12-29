"""Shared helpers of the ``review`` and ``pr_review`` steps (issue #218)."""

from __future__ import annotations

import json

import pytest

from fabrikant.runmodel import FailureKind
from fabrikant.steps import review
from fabrikant.steps.review import _parse_verdict


@pytest.mark.parametrize(
    ("step", "env", "expected"),
    [
        ({"backend": " codex "}, "claude_code", "codex"),
        ({}, "claude_code", "claude_code"),
        ({}, None, review.DEFAULT_REVIEW_BACKEND),
        ({"backend": ""}, "", review.DEFAULT_REVIEW_BACKEND),
    ],
)
def test_resolve_backend(monkeypatch, step, env, expected):
    if env is None:
        monkeypatch.delenv("FABRIKANT_AGENT_BACKEND", raising=False)
    else:
        monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", env)
    assert review._resolve_backend(step) == expected


def test_cold_critic_requires_model():
    err = review._check_cold_critic("", {}, "pr_review")
    assert err is not None
    assert err["summary"] == "pr_review: model fehlt (Pflicht)"
    assert err["failure_kind"] == FailureKind.ENVIRONMENT.value


def test_cold_critic_rejects_builder_model():
    err = review._check_cold_critic("m1", {"last_agent_model": " m1 "}, "review-Step")
    assert err is not None
    assert err["summary"].startswith("review-Step: model muss ≠ Builder-Modell sein (m1)")


@pytest.mark.parametrize("ctx", [{}, {"last_agent_model": "m2"}, {"last_agent_model": None}])
def test_cold_critic_accepts_different_or_unknown_builder(ctx):
    assert review._check_cold_critic("m1", ctx, "review-Step") is None


@pytest.mark.parametrize(
    ("model", "builder", "expected"),
    [
        ("m1", "m1", True),
        (" m1 ", " m1 ", True),
        ("m1", "m2", False),
        ("m1", "", False),
        ("", "m1", False),
        ("", "", False),
    ],
)
def test_same_model(model, builder, expected):
    assert review._same_model(model, builder) is expected


def test_finding_label_tolerates_missing_fields():
    assert review._finding_label({}) == "[?] "
    assert review._finding_label({"severity": "high", "text": "x"}) == "[high] x"


def test_summarize_findings_empty():
    assert review._summarize_findings([]) == "ohne Findings"


def test_summarize_findings_caps_at_limit():
    findings = [{"severity": "low", "text": str(i)} for i in range(review.SUMMARY_FINDINGS + 2)]
    out = review._summarize_findings(findings)
    assert out.count("[low]") == review.SUMMARY_FINDINGS
    assert out.endswith(f"[low] {review.SUMMARY_FINDINGS - 1}")


def test_review_field_with_extras():
    verdict = {"verdict": "approved", "findings": [], "summary": 3}
    assert review._review_field(verdict, "m", pr=7, round=2) == {
        "verdict": "approved",
        "model": "m",
        "findings": [],
        "acceptance": [],
        "summary": "3",
        "pr": 7,
        "round": 2,
    }


def test_review_field_without_summary():
    assert review._review_field({"verdict": "changes_requested", "findings": []}, "m")["summary"] == ""


def test_review_field_carries_acceptance():
    """ADR 0013: AC verification (including `unverifiable`) lands in the run record."""
    verdict = {
        "verdict": "approved",
        "findings": [],
        "summary": "ok",
        "acceptance": [{"criterion": "AC", "status": "unverifiable", "evidence": "only in production"}],
    }
    assert review._review_field(verdict, "m")["acceptance"] == [
        {"criterion": "AC", "status": "unverifiable", "evidence": "only in production"}
    ]


# ---------------------------------------------------------------- acceptance (ADR 0013 stage 2)
def test_validate_acceptance_missing_is_empty():
    assert review._validate_acceptance(None) == []


def test_validate_acceptance_valid():
    raw = [
        {"criterion": "Tests green", "status": "met", "evidence": "pytest"},
        {"criterion": "Runtime behavior", "status": "unverifiable"},  # evidence optional
    ]
    assert review._validate_acceptance(raw) == [
        {"criterion": "Tests green", "status": "met", "evidence": "pytest"},
        {"criterion": "Runtime behavior", "status": "unverifiable", "evidence": ""},
    ]


@pytest.mark.parametrize(
    "raw",
    [
        "met",  # not a list
        ["string"],  # entry not a dict
        [{"status": "met"}],  # criterion missing
        [{"criterion": "  ", "status": "met"}],  # empty criterion
        [{"criterion": "x"}],  # status missing
        [{"criterion": "x", "status": "maybe"}],  # unknown status
        [{"criterion": "x", "status": "MET"}],  # status is case-sensitive
    ],
)
def test_validate_acceptance_invalid_rejected(raw):
    """Invalid structure is rejected (None), not silently ignored."""
    assert review._validate_acceptance(raw) is None


def test_parse_verdict_acceptance_valid():
    d = _parse_verdict(
        '{"verdict": "approved", "findings": [], "summary": "ok", '
        '"acceptance": [{"criterion": "c", "status": "met", "evidence": "e"}]}'
    )
    assert d["acceptance"] == [{"criterion": "c", "status": "met", "evidence": "e"}]


def test_parse_verdict_acceptance_missing_defaults_empty():
    d = _parse_verdict('{"verdict": "approved", "findings": [], "summary": "ok"}')
    assert d["acceptance"] == []


@pytest.mark.parametrize(
    "acceptance",
    [
        "met",
        [{"status": "met"}],
        [{"criterion": "c", "status": "maybe", "evidence": "e"}],
    ],
)
def test_parse_verdict_rejects_invalid_acceptance(acceptance):
    """Invalid acceptance JSON → no verdict (step fails, no silent pass)."""
    text = json.dumps({"verdict": "approved", "findings": [], "summary": "ok", "acceptance": acceptance})
    assert _parse_verdict(text) is None


def test_parse_verdict_maps_alternative_finding_keys():
    """A finding under a key other than ``text`` (local-model deviation, #297) keeps its
    text — the first non-empty value of FINDING_TEXT_KEYS wins, extra keys survive."""
    d = _parse_verdict(
        json.dumps(
            {
                "verdict": "changes_requested",
                "findings": [
                    {"severity": "high", "description": "desc text"},
                    {"severity": "low", "message": "msg text", "path": "a.py", "line": 3},
                ],
                "summary": "ok",
            }
        )
    )
    assert d["findings"][0] == {"severity": "high", "text": "desc text"}
    assert d["findings"][1] == {"severity": "low", "text": "msg text", "path": "a.py", "line": 3}


def test_parse_verdict_rejects_finding_without_text():
    """A dict finding with no usable text anywhere → invalid verdict (never an empty line)."""
    text = json.dumps({"verdict": "changes_requested", "findings": [{"severity": "high"}], "summary": "ok"})
    assert _parse_verdict(text) is None


@pytest.mark.parametrize("entry", ["", "   ", None])
def test_parse_verdict_rejects_textless_non_dict_finding(entry):
    """A prose entry (non-dict) with no usable text — empty, whitespace-only or ``null`` —
    invalidates the verdict too: it must never surface as an empty ``- [medium]`` line."""
    text = json.dumps({"verdict": "changes_requested", "findings": [entry], "summary": "ok"})
    assert _parse_verdict(text) is None


def test_parse_verdict_keeps_non_dict_findings():
    """Prose instead of an object becomes a medium finding with its text."""
    d = _parse_verdict('{"verdict": "changes_requested", "findings": ["plain prose"], "summary": "ok"}')
    assert d["findings"] == [{"severity": "medium", "text": "plain prose"}]
