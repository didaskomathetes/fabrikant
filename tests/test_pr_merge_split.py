"""pr_merge split: extracted modules and the ``fabrikant.steps.pr_merge`` facade.

Covers re-export identity, shared-state aliasing, the facade not carrying the moved
implementations inline, patchable collaborators resolving through the facade and the
extracted modules being importable without a facade cycle.
"""

from __future__ import annotations

import ast
from types import SimpleNamespace

import pytest

from fabrikant import config
from fabrikant.steps import pr_merge, pr_merge_direct, pr_merge_queue, pr_merge_update

MODULES = (pr_merge_update, pr_merge_queue, pr_merge_direct)


def _defined(module) -> set[str]:
    source = (config.PACKAGE_DIR / "steps" / f"{module.__name__.rsplit('.', 1)[1]}.py").read_text(encoding="utf-8")
    names: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
                elif isinstance(target, (ast.Tuple, ast.List)):
                    names.update(e.id for e in target.elts if isinstance(e, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_moved_names_reexported_identically():
    for module in MODULES:
        for name in _defined(module) - {"_pm"}:
            assert getattr(pr_merge, name) is getattr(module, name), name
            assert name in pr_merge.__all__, name


def test_facade_no_longer_defines_moved_implementation():
    moved = set().union(*(_defined(m) - {"_pm"} for m in MODULES))
    assert not ((_defined(pr_merge) - {"__all__"}) & moved)
    assert {"_step_pr_merge", "_merge", "_apply_update_branch"} <= _defined(pr_merge)


@pytest.mark.parametrize("module_name", ["pr_merge_update", "pr_merge_queue", "pr_merge_direct"])
def test_extracted_modules_do_not_import_facade_at_module_load(module_name):
    source = (config.PACKAGE_DIR / "steps" / f"{module_name}.py").read_text(encoding="utf-8")
    imported = {
        node.module for node in ast.parse(source).body if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    assert "pr_merge" not in imported and "steps.pr_merge" not in imported


def test_shared_state_aliasing():
    assert pr_merge._queue_cache is pr_merge_queue._queue_cache
    assert pr_merge._queue_cache_lock is pr_merge_queue._queue_cache_lock
    assert pr_merge._HOST_ERRORS is pr_merge_update._HOST_ERRORS
    assert pr_merge.Emit is pr_merge_update.Emit
    assert pr_merge._StaleQueue is pr_merge_queue._StaleQueue
    assert pr_merge._BranchUpdate is pr_merge_update._BranchUpdate
    assert pr_merge._QueueMerge is pr_merge_queue._QueueMerge


def test_queue_cache_resolves_through_facade(monkeypatch):
    cache: dict = {}
    monkeypatch.setattr(pr_merge, "_queue_cache", cache)
    pr_merge._remember_queue(object(), "o/r", "main", None)  # type: ignore[arg-type]
    assert cache
    pr_merge.clear_queue_cache()
    assert cache == {}


def test_warning_emitter_resolves_through_facade(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(pr_merge, "_warn", lambda emit, note: emit(f"PATCHED {note}") or " (patched)")
    queue = SimpleNamespace(merge_method="squash")
    qm = pr_merge._QueueMerge(object(), "o/r", 7, {"method": "merge"}, lines.append)  # type: ignore[arg-type]
    qm._notes(queue)  # type: ignore[arg-type]
    assert lines and lines[0].startswith("PATCHED ")


def test_patched_backoff_constant_resolves_through_facade(monkeypatch):
    monkeypatch.setattr(pr_merge, "_UPDATE_HOST_ERROR_BACKOFF_S", 0.25)
    backoff = pr_merge._HostErrorBackoff()
    assert backoff.next() == 0.25
