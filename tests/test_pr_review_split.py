"""pr_review split: extracted modules and the ``fabrikant.steps.pr_review`` facade.

Covers re-export identity, shared module/state aliasing, the facade not carrying the
moved implementations inline, and patchable collaborators resolving through the facade.
"""

from __future__ import annotations

import ast
from types import SimpleNamespace
from typing import Any, cast

import pytest

from fabrikant import config
from fabrikant.steps import pr_review, pr_review_fix, pr_review_loop, pr_review_posting

MODULES = (pr_review_posting, pr_review_fix, pr_review_loop)


def _defined(module) -> set[str]:
    source = (config.PACKAGE_DIR / "steps" / f"{module.__name__.rsplit('.', 1)[1]}.py").read_text(encoding="utf-8")
    names: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_moved_names_reexported_identically():
    for module in MODULES:
        for name in _defined(module) - {"_pr"}:
            assert getattr(pr_review, name) is getattr(module, name), name
            assert name in pr_review.__all__, name


def test_facade_no_longer_defines_moved_implementation():
    moved = set().union(*(_defined(m) - {"_pr"} for m in MODULES))
    assert not ((_defined(pr_review) - {"__all__"}) & moved)
    assert {"_step_pr_review"} <= _defined(pr_review)


@pytest.mark.parametrize("name", ["json", "os", "re", "time", "dataclass", "field"])
def test_shared_module_aliases(name):
    assert (
        getattr(pr_review, name) is getattr(pr_review_fix, name, None)
        or getattr(pr_review, name) is getattr(pr_review_posting, name, None)
        or getattr(pr_review, name) is getattr(pr_review_loop, name, None)
    )


def test_shared_state_aliasing():
    assert pr_review.READ_ONLY_REVIEWER is pr_review_loop.READ_ONLY_REVIEWER
    assert pr_review.REVIEWER_PERMISSIONS is pr_review_loop.REVIEWER_PERMISSIONS
    assert pr_review.REVIEWER_DENIED_TOOLS is pr_review_loop.REVIEWER_DENIED_TOOLS
    assert pr_review.REVIEW_MARKER_RE is pr_review_posting.REVIEW_MARKER_RE
    assert pr_review._ANY_FABRIKANT_MARKER_RE is pr_review_posting._ANY_FABRIKANT_MARKER_RE
    assert pr_review._MENTION_RE is pr_review_posting._MENTION_RE
    assert pr_review._SEVERITY_RANK is pr_review_posting._SEVERITY_RANK
    assert pr_review._LoopState is pr_review_loop._LoopState
    assert pr_review._PendingFix is pr_review_fix._PendingFix
    assert pr_review._Reviewed is pr_review_loop._Reviewed
    assert pr_review._Posted is pr_review_loop._Posted


@pytest.mark.parametrize("module_name", ["pr_review_posting", "pr_review_fix", "pr_review_loop"])
def test_extracted_modules_do_not_import_facade_at_module_load(module_name):
    source = (config.PACKAGE_DIR / "steps" / f"{module_name}.py").read_text(encoding="utf-8")
    imported = {
        node.module for node in ast.parse(source).body if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    assert "pr_review" not in imported and "steps.pr_review" not in imported


def test_posting_resolves_patch_targets_through_facade(monkeypatch):
    monkeypatch.setattr(pr_review, "_finding_label", lambda f: f"patched {f['text']}")
    assert pr_review_posting._format_findings([{"severity": "high", "text": "x"}]) == "- patched x"
    monkeypatch.setattr(pr_review, "_login_key", lambda value: "patched")
    assert pr_review_posting._allowed_mentions({"allowed_mentions": ["@Someone"]}) == frozenset({"patched"})


def test_fix_resolves_patch_targets_through_facade(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(pr_review, "_format_findings", lambda findings: "- finding")
    monkeypatch.setattr(pr_review, "render_extra_context", lambda ctx, step, emit: "")
    monkeypatch.setattr(pr_review, "with_human_decision", lambda prompt, ctx: prompt)
    monkeypatch.setattr(pr_review, "_cap", lambda value: str(value))
    monkeypatch.setattr(pr_review, "_requirements", lambda ctx: "")
    monkeypatch.setattr(pr_review, "_fix_step", lambda ctx, step: called.append("step") or {"backend": "b"})
    monkeypatch.setattr(pr_review, "_git", lambda ctx, base, *args: "")
    monkeypatch.setattr(
        pr_review, "_step_agent_backend", lambda ctx, step, emit, backend, prompt: {"ok": False, "summary": "stop"}
    )
    res = pr_review_fix._fix_round([{"text": "f"}], "diff", {"workdir": "/tmp"}, {}, lambda _m: None)
    assert res == {"ok": False, "summary": "stop"}
    assert called == ["step"]


def test_loop_resolves_patch_targets_through_facade(monkeypatch):
    monkeypatch.setattr(pr_review, "_review_round", lambda *a, **k: {"ok": False, "summary": "stub"})
    provider = cast(Any, object())
    result = pr_review_loop._review_loop(
        {}, {}, lambda _m: None, provider, provider, "o/r", 1, 0, False, pr_review_loop._LoopState()
    )
    assert result == {"ok": False, "summary": "stub"}


def test_reviewer_step_resolves_read_only_defaults_through_facade(monkeypatch):
    monkeypatch.setattr(
        pr_review,
        "READ_ONLY_REVIEWER",
        {"fake": SimpleNamespace(applies=lambda step: True, key="sandbox", step_value=lambda: "read-only")},
    )
    step = pr_review_loop._reviewer_step({"model": "m"}, "fake")
    assert step["sandbox"] == "read-only"
