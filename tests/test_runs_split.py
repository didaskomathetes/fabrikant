"""Run package layout: facade re-exports, compatibility aliases and import seams.

Covers the re-export identity of the former ``runs`` module surface, the thirteen legacy
top-level modules resolving to the same module objects as their ``fabrikant.runs.*``
counterparts (including attribute rebinding reaching live code), the thin-shim shape of the
legacy paths, the layering guard (moved modules use sibling imports, not the legacy shims),
the packaged migrations directory and the ``log`` logger/submodule name separation.
"""

from __future__ import annotations

import ast
import importlib
import logging
import sys
from unittest.mock import patch

import pytest

import fabrikant
from fabrikant import config, runs
from fabrikant.runs import api

ALIASES = {
    "runstore": "store",
    "runstore_sql": "store_sql",
    "runstore_state": "store_state",
    "runschema": "schema",
    "runmodel": "model",
    "runlog": "log",
    "runartifacts": "artifacts",
    "run_lease": "lease",
    "runquery": "query",
    "runsearch": "search",
    "runrequest": "request",
    "runmigrate": "migrate",
    "runmeta": "meta",
}


def _defined(module) -> set[str]:
    """Top-level names defined (not imported) by ``module``."""
    path = config.PACKAGE_DIR / "runs" / f"{module.__name__.rsplit('.', 1)[1]}.py"
    names: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_public_surface_reexports_api_names():
    for name in _defined(api):
        assert getattr(runs, name) is getattr(api, name), name


def test_facade_resolves_imported_api_attributes():
    assert runs.config is api.config
    assert runs.STORE is api.STORE
    assert runs.Run is api.Run


@pytest.mark.parametrize("alias_name, target_name", ALIASES.items())
def test_compatibility_aliases_are_same_module_objects(alias_name, target_name):
    target = importlib.import_module(f"fabrikant.runs.{target_name}")
    alias = importlib.import_module(f"fabrikant.{alias_name}")
    assert alias is target
    assert getattr(fabrikant, alias_name) is target


@pytest.mark.parametrize(
    "alias_name, attr", [("runstore", "STORE"), ("runmodel", "Run"), ("runmigrate", "migrate_runs")]
)
def test_alias_attribute_rebinding_reaches_live_module(alias_name, attr, monkeypatch):
    alias = importlib.import_module(f"fabrikant.{alias_name}")
    target = importlib.import_module(f"fabrikant.runs.{ALIASES[alias_name]}")
    marker = object()
    monkeypatch.setattr(alias, attr, marker)
    assert getattr(target, attr) is marker
    monkeypatch.setattr(target, attr, marker)
    assert getattr(alias, attr) is marker


def test_facade_rebinding_reaches_root_impl(monkeypatch):
    def marker():
        return None

    original = runs.get_run
    monkeypatch.setattr(runs, "get_run", marker)
    assert api.get_run is marker
    assert runs.get_run is marker
    # The live code in api resolves its own globals, so the patch is seen there too.
    monkeypatch.setattr(api, "STORE", type("S", (), {"get_record": lambda *a: {"id": "x"}})())
    assert runs.STORE.get_record("x") == {"id": "x"}
    monkeypatch.setattr(runs, "get_run", original)
    assert api.get_run is original


def test_rebinding_restored_when_patch_context_ends():
    original = runs.get_run

    def marker():
        return None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(runs, "get_run", marker)
        assert api.get_run is marker
        assert runs.get_run is marker
    assert api.get_run is original
    assert runs.get_run is original


def test_mock_patch_restores_facade_attribute():
    original = runs.get_run

    def marker():
        return None

    with patch("fabrikant.runs.get_run", marker):
        assert api.get_run is marker
        assert runs.get_run is marker
    assert api.get_run is original
    assert runs.get_run is original


def test_facade_new_attribute_stays_on_package(monkeypatch):
    monkeypatch.setattr(runs, "_runs_split_test_only", 42, raising=False)
    assert runs._runs_split_test_only == 42
    assert not hasattr(api, "_runs_split_test_only")


def test_facade_unknown_attribute_raises():
    with pytest.raises(AttributeError):
        _ = runs._does_not_exist_split_test


def test_facade_without_api_raises_attribute_error(monkeypatch):
    monkeypatch.delitem(sys.modules, "fabrikant.runs.api")
    with pytest.raises(AttributeError):
        _ = runs._does_not_exist_split_test
    monkeypatch.setattr(runs, "_runs_split_without_api", 7, raising=False)
    assert runs._runs_split_without_api == 7


def test_importing_log_submodule_keeps_api_logger():
    log_module = importlib.import_module("fabrikant.runs.log")
    assert isinstance(api._log, logging.Logger)
    assert log_module is sys.modules["fabrikant.runs.log"]
    assert log_module is sys.modules["fabrikant.runlog"]


@pytest.mark.parametrize("alias_name", ALIASES)
def test_top_level_files_are_alias_shims_only(alias_name):
    source = (config.PACKAGE_DIR / f"{alias_name}.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert not [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]


def _imported_names(source: str) -> set[str]:
    """All dotted import components in ``source`` (relative and absolute)."""
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            imported.update((node.module or "").split("."))
            if node.module in (None, "fabrikant"):
                imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported.update(alias.name.split("."))
    return imported


@pytest.mark.parametrize("target_name", [*ALIASES.values(), "api"])
def test_moved_modules_use_sibling_and_parent_imports_not_legacy_shims(target_name):
    source = (config.PACKAGE_DIR / "runs" / f"{target_name}.py").read_text(encoding="utf-8")
    assert not _imported_names(source) & {*ALIASES}


@pytest.mark.parametrize(
    "source",
    [
        "from ..runstore import X\n",
        "from .. import runstore\n",
        "from fabrikant.runstore import X\n",
        "import fabrikant.runstore\n",
    ],
)
def test_layering_check_catches_legacy_shim_imports(source):
    assert _imported_names(source) & {*ALIASES}


def test_layering_check_accepts_sibling_and_parent_imports():
    source = "from .. import config\nfrom . import store\nfrom ..specs import load_projects\n"
    assert not _imported_names(source) & {*ALIASES}


def test_migrations_directory_is_packaged():
    from fabrikant.runs.store_sql import MIGRATIONS_DIR

    assert MIGRATIONS_DIR == config.PACKAGE_DIR / "migrations"
    assert MIGRATIONS_DIR.is_dir()
    env_py = (MIGRATIONS_DIR / "env.py").read_text(encoding="utf-8")
    assert "fabrikant.runs.schema" in env_py and "fabrikant.runs.store_sql" in env_py
