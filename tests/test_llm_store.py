"""Active LLM choice in the store (ADR 0052, ADR 0034 follow-up): store API, migration, legacy import, cache TTL."""

import os

import pytest
from alembic import command
from pg_support import sqlite_only
from sqlalchemy import inspect

from fabrikant import llm
from fabrikant.runstore import ActiveLlm, BaseRunStore, RunStoreError
from fabrikant.runstore_sql import alembic_config, make_engine, migrate


@pytest.fixture
def providers(monkeypatch, tmp_path):
    """Two env providers ``a``/``b``, a per-test legacy file path and a clean cache."""
    for k in list(os.environ):
        if k.startswith("FABRIKANT_LLM"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "a,b")
    for n in ("A", "B"):
        monkeypatch.setenv(f"FABRIKANT_LLM_{n}_URL", f"http://{n.lower()}")
        monkeypatch.setenv(f"FABRIKANT_LLM_{n}_MODEL", "m")
    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    llm.reset_cache()
    yield tmp_path / "active_llm"
    llm.reset_cache()


# ---------------------------------------------------------------- store API
def test_store_active_llm_roundtrip(store):
    assert store.active_llm() is None
    assert store.active_llm_put(ActiveLlm("a", "big")) is True
    assert store.active_llm_put(ActiveLlm("b"), if_absent=True) is False
    assert store.active_llm() == ActiveLlm("a", "big")
    assert store.active_llm_put(ActiveLlm("b")) is True
    assert store.active_llm() == ActiveLlm("b", "")


def test_store_rejects_empty_provider(store):
    with pytest.raises(RunStoreError):
        store.active_llm_put(ActiveLlm(""))
    assert store.active_llm() is None


def test_base_store_keeps_no_active_llm(monkeypatch):
    monkeypatch.setattr(BaseRunStore, "__abstractmethods__", frozenset())
    base = BaseRunStore.__new__(BaseRunStore)
    with pytest.raises(RunStoreError):
        base.active_llm()
    with pytest.raises(RunStoreError):
        base.active_llm_put(ActiveLlm("a"))


@sqlite_only
def test_active_llm_migration_downgrade_and_reupgrade(tmp_path):
    """0020 creates ``active_llm``; downgrading to 0019 drops it, upgrading recreates it."""
    engine = make_engine(f"sqlite:///{tmp_path / 'm.db'}")
    migrate(engine)
    cfg = alembic_config()
    with engine.connect() as conn, conn.begin():
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0019")
    with engine.connect() as conn:
        assert "active_llm" not in inspect(conn).get_table_names()
    migrate(engine)
    with engine.connect() as conn:
        assert "active_llm" in inspect(conn).get_table_names()
    engine.dispose()


# ---------------------------------------------------------------- llm on top of the store
def test_set_active_persists_in_store_not_file(providers):
    llm.set_active("b", "big")
    assert llm.STORE.active_llm() == ActiveLlm("b", "big")
    assert not providers.exists()
    llm.reset_cache()  # simulated restart
    assert llm.active_name() == "b" and llm.active_model() == "big"


def test_legacy_file_is_imported_once_and_renamed(providers):
    providers.write_text("b\nbig\n")
    assert llm.active_name() == "b" and llm.active_model() == "big"
    assert not providers.exists()
    assert providers.with_name("active_llm.migrated").exists()
    assert llm.STORE.active_llm() == ActiveLlm("b", "big")


def test_legacy_file_does_not_override_store_choice(providers):
    llm.STORE.active_llm_put(ActiveLlm("a", "x"))
    providers.write_text("b\n")
    assert llm.active_name() == "a" and llm.active_model() == "x"


def test_empty_or_unreadable_legacy_file_is_skipped(providers):
    providers.write_text("\n")
    assert llm.active_name() == "a"  # default; nothing imported
    assert llm.STORE.active_llm() is None
    llm._import_legacy(providers.parent)  # a directory: read_text raises an OSError
    assert llm.STORE.active_llm() is None
    providers.write_bytes(b"\xff\xfe\n")  # not valid UTF-8: read_text raises UnicodeDecodeError
    llm._import_legacy(providers)
    assert llm.STORE.active_llm() is None


def test_store_failure_falls_back_to_default(providers, monkeypatch):
    def boom():
        raise RunStoreError("db down")

    from fabrikant.runstore import sql_store

    monkeypatch.setattr(sql_store(llm.STORE), "active_llm", boom)
    assert llm.active_name() == "a" and llm.active_model() == ""


def test_choice_of_another_instance_applies_after_cache_ttl(providers, monkeypatch):
    llm.set_active("a")
    llm.STORE.active_llm_put(ActiveLlm("b", "big"))  # another instance on the same database
    assert llm.active_name() == "a"  # still cached
    monkeypatch.setattr(llm, "_active_cache_at", llm._active_cache_at - llm.ACTIVE_CACHE_TTL_S)
    assert llm.active_name() == "b" and llm.active_model() == "big"
