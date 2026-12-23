"""Retry package layout: facade re-exports, compatibility aliases and import seams.

Covers the re-export identity, the alias modules resolving to the same module objects as
their ``fabrikant.retry.*`` counterparts, the import seams (store/triggers stay free of
``runs``/``engine``/``scheduler``/``chains``/``attempts``) and the attempt module resolving
its patchable collaborators through the facade (so ``retry_chains.*`` patches reach the
moved code).
"""

import ast
import importlib

import pytest

import fabrikant
from fabrikant import config, retry, retry_attempts, retry_chain_store, retry_chains, retry_triggers
from fabrikant.retry import attempts, chain_store, chains, policy, triggers

STORE_NAMES = (
    "ChainState",
    "CHAIN_TRANSITIONS",
    "RetryChain",
    "ChainStore",
    "ClaimConflict",
    "RetryBlocked",
    "ChainStoreCorrupt",
    "_UNSET",
    "_parse_iso",
)
TRIGGER_NAMES = (
    "policy_for",
    "trigger_key",
    "key_for_record",
    "trigger_repo",
    "parse_trigger_key",
    "pr_reconciles_per_head",
    "pr_accepts_closed",
    "pr_accepts_forks",
    "cron_min_interval",
    "validate_retry_cron",
    "_cron_interval_cache",
    "_trigger_for_key",
    "_GH_KEY_RE",
)
ATTEMPT_NAMES = ("ATTEMPT_START_DEFER", "_Attempt", "_spawn_manual", "start_due_attempts", "release_stale_claims")


@pytest.mark.parametrize(
    ("module", "name"),
    [(retry_chain_store, n) for n in STORE_NAMES]
    + [(retry_triggers, n) for n in TRIGGER_NAMES]
    + [(retry_attempts, n) for n in ATTEMPT_NAMES],
)
def test_moved_names_reexported_identically(module, name):
    assert getattr(retry_chains, name) is getattr(module, name)


def test_public_surface_resolves():
    for name in retry_chains.__all__:
        assert hasattr(retry_chains, name), name


def test_retry_package_public_surface_resolves():
    for name in retry.__all__:
        assert hasattr(retry, name), name
    for name in ("RetryPolicy", "parse_duration", "format_duration", "DEFAULT_MAX", "DEFAULT_BACKOFF"):
        assert getattr(retry, name) is getattr(policy, name), name


@pytest.mark.parametrize(
    ("alias_name", "target"),
    [
        ("retry_chains", chains),
        ("retry_attempts", attempts),
        ("retry_chain_store", chain_store),
        ("retry_triggers", triggers),
    ],
)
def test_compatibility_aliases_are_same_module_objects(alias_name, target):
    alias = importlib.import_module(f"fabrikant.{alias_name}")
    assert alias is target
    assert getattr(fabrikant, alias_name) is target


def test_alias_attribute_rebinding_reaches_live_code(monkeypatch):
    def marker():
        return None

    monkeypatch.setattr(retry_chain_store, "ChainStore", marker)
    assert chain_store.ChainStore is marker
    assert retry_chains.ChainStore is not marker  # facade owns its patchable symbol
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: marker)
    assert chains.ChainStore() is marker
    assert attempts._rc() is chains


@pytest.mark.parametrize("alias_name", ["retry_chains", "retry_attempts", "retry_chain_store", "retry_triggers"])
def test_top_level_files_are_alias_shims_only(alias_name):
    source = (config.PACKAGE_DIR / f"{alias_name}.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert not [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]


@pytest.mark.parametrize("module_name", ["retry.chain_store", "retry.triggers"])
def test_store_and_triggers_do_not_import_runs_or_engine(module_name):
    source = (config.PACKAGE_DIR / f"{module_name.replace('.', '/')}.py").read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[-1])
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
    assert not imported & {"runs", "engine", "scheduler", "chains", "attempts", "retry_chains", "retry_attempts"}


def test_attempts_resolve_collaborators_through_facade(monkeypatch, tmp_path):
    """A ``retry_chains.ChainStore``/``load_projects`` patch reaches :func:`start_due_attempts`."""
    store = retry_chain_store.ChainStore(path=tmp_path / "chains.json")
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: pytest.fail("no due chain: specs not loaded"))
    assert retry_attempts._rc() is retry_chains
    assert retry_attempts.start_due_attempts() == []


def test_trigger_key_helpers():
    spec = {"loops": {"l": {"triggers": [{"type": "on_pr", "reconcile": config.RECONCILE_PER_HEAD}]}}}
    assert retry_triggers.pr_reconciles_per_head(spec, "l") is True
    assert retry_triggers.pr_reconciles_per_head({"loops": {"l": {}}}, "l") is False
    assert retry_triggers.parse_trigger_key("pr:o/r#7") == ("pr", "o/r", 7)
    assert retry_triggers.parse_trigger_key("cron:* * * * *") is None
