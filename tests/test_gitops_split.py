"""Gitops split: extracted modules keep resolving through the ``fabrikant.gitops`` facade.

Covers re-export identity, shared module/state aliasing and patchable collaborators
resolved through the facade at call time.
"""

from __future__ import annotations

import ast

import pytest

from fabrikant import config, gitops, gitops_github, gitops_http, gitops_lease, gitops_worktree

MODULES = (gitops_worktree, gitops_lease, gitops_github, gitops_http)


def _defined(module) -> set[str]:
    source = (config.PACKAGE_DIR / f"{module.__name__.rsplit('.', 1)[1]}.py").read_text(encoding="utf-8")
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
        for name in _defined(module) - {"_g"}:
            assert getattr(gitops, name) is getattr(module, name), name
            assert name in gitops.__all__, name


def test_facade_no_longer_defines_moved_implementation():
    moved = set().union(*(_defined(m) - {"_g"} for m in MODULES))
    assert not ((_defined(gitops) - {"__all__"}) & moved)
    assert "_g" not in _defined(gitops)


def test_shared_module_aliases():
    assert gitops.config is gitops_worktree.config is gitops_lease.config is gitops_github.config
    assert gitops.netretry is gitops_worktree.netretry is gitops_http.netretry
    assert gitops.httpsafe is gitops_http.httpsafe
    assert gitops.subprocess is gitops_worktree.subprocess
    assert gitops.shutil is gitops_worktree.shutil
    assert gitops.urllib.request is gitops_http.urllib.request


def test_shared_state_aliasing():
    assert gitops._active_leases is gitops_lease._active_leases
    assert gitops._active_leases_cond is gitops_lease._active_leases_cond
    assert gitops._project is gitops_github._project


def test_github_helpers_resolve_patch_targets_through_facade(monkeypatch):
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": f"tok-{role}")
    assert gitops._gh_token("reviewer") == "tok-reviewer"
    monkeypatch.setattr(gitops, "_gh_wrapper_dir", lambda role, path: None)
    assert gitops.github_env("dev")["GH_TOKEN"] == "tok-dev"


def test_http_helpers_resolve_patch_targets_through_facade(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t: calls.append(u) or [{"number": 1}])
    assert gitops._gh_dependencies("o/r", 7, "tok") == [{"number": 1}]
    assert calls == ["https://api.github.com/repos/o/r/issues/7/dependencies/blocked_by?per_page=100"]
    monkeypatch.setattr(gitops, "_gh_request", lambda req: b"diff")
    assert gitops._gh_diff("o/r", 7, "tok") == "diff"


def test_lease_heartbeat_resolves_write_through_facade(monkeypatch, tmp_path):
    wt = tmp_path / "p" / "r"
    wt.mkdir(parents=True)
    lease = gitops.HeartbeatLease(wt)
    gitops.write_lease(wt, lease._token)
    calls: list[tuple[object, str | None]] = []
    monkeypatch.setattr(gitops, "write_lease", lambda w, t=None: calls.append((w, t)) or t)
    assert lease._renew() is True
    assert calls == [(wt, lease._token)]


def test_worktree_remote_helpers_resolve_patch_targets_through_facade(monkeypatch, tmp_path):
    calls: list[tuple[object, tuple[str, ...]]] = []
    monkeypatch.setattr(gitops, "_git_remote", lambda repo, *args, **kw: calls.append((repo, args)))
    gitops._git_fetch(tmp_path, "feat")
    assert calls == [(tmp_path, ("fetch", "origin", gitops.tracking_refspec("feat")))]


@pytest.mark.parametrize("module_name", ["gitops_worktree", "gitops_lease", "gitops_github", "gitops_http"])
def test_extracted_modules_do_not_import_facade_at_module_load(module_name):
    source = (config.PACKAGE_DIR / f"{module_name}.py").read_text(encoding="utf-8")
    imported = {
        node.module for node in ast.parse(source).body if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    assert "gitops" not in imported
