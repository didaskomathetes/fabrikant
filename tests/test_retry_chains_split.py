"""Retry-chains split: the extracted modules keep resolving through ``fabrikant.retry_chains``.

Covers the re-export identity, the import seams (store/triggers stay free of
``runs``/``engine``) and the attempt module resolving its patchable collaborators
through the facade (so ``retry_chains.*`` patches reach the moved code).
"""

import ast

import pytest

from fabrikant import config, retry_attempts, retry_chain_store, retry_chains, retry_triggers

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


@pytest.mark.parametrize("module_name", ["retry_chain_store", "retry_triggers"])
def test_store_and_triggers_do_not_import_runs_or_engine(module_name):
    source = (config.PACKAGE_DIR / f"{module_name}.py").read_text(encoding="utf-8")
    imported = {
        node.module for node in ast.parse(source).body if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    assert not imported & {"runs", "engine", "scheduler", "retry_chains", "retry_attempts"}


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
