"""Gitops split: extracted modules keep resolving through the ``fabrikant.gitops`` facade.

Covers re-export identity, compatibility shims, shared module/state aliasing and
patchable collaborators resolved through the facade at call time.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from fabrikant import (
    config,
    gitauth,
    gitenv,
    gitops,
    gitops_github,
    gitops_http,
    gitops_lease,
    gitops_worktree,
    gitstage,
)
from fabrikant.gitops import auth, env, github, http, lease, stage, worktree

MODULES = (worktree, lease, github, http)


def _defined(module) -> set[str]:
    assert module.__file__ is not None
    source = Path(module.__file__).read_text(encoding="utf-8")
    names: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_moved_modules_live_in_gitops_subpackage():
    for module in (*MODULES, auth, env, stage):
        assert module.__file__ is not None
        assert Path(module.__file__).parent == config.PACKAGE_DIR / "gitops", module.__name__


def test_compatibility_shims_alias_subpackage_modules():
    assert gitops_worktree is worktree
    assert gitops_lease is lease
    assert gitops_github is github
    assert gitops_http is http
    assert gitauth is auth
    assert gitenv is env
    assert gitstage is stage
    assert stage.hardened_git_env is env.hardened_git_env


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
    assert gitops.config is worktree.config is lease.config is github.config
    assert gitops.netretry is worktree.netretry is http.netretry
    assert gitops.httpsafe is http.httpsafe
    assert gitops.subprocess is worktree.subprocess
    assert gitops.shutil is worktree.shutil
    assert gitops.urllib.request is http.urllib.request


def test_shared_state_aliasing():
    assert gitops._active_leases is lease._active_leases
    assert gitops._active_leases_cond is lease._active_leases_cond
    assert gitops._project is github._project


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
    lease_obj = gitops.HeartbeatLease(wt)
    gitops.write_lease(wt, lease_obj._token)
    calls: list[tuple[object, str | None]] = []
    monkeypatch.setattr(gitops, "write_lease", lambda w, t=None: calls.append((w, t)) or t)
    assert lease_obj._renew() is True
    assert calls == [(wt, lease_obj._token)]


def test_worktree_remote_helpers_resolve_patch_targets_through_facade(monkeypatch, tmp_path):
    calls: list[tuple[object, tuple[str, ...]]] = []
    monkeypatch.setattr(gitops, "_git_remote", lambda repo, *args, **kw: calls.append((repo, args)))
    gitops._git_fetch(tmp_path, "feat")
    assert calls == [(tmp_path, ("fetch", "origin", gitops.tracking_refspec("feat")))]


@pytest.mark.parametrize("module", MODULES)
def test_extracted_modules_do_not_import_facade_at_module_load(module):
    assert module.__file__ is not None
    source = Path(module.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)
    assert not any(name == "gitops" or name.endswith(".gitops") for name in imported)
