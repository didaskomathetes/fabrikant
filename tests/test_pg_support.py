"""pg_support: each test gets a copy of the migrated template, dropped after the test; a failed drop is logged."""

from __future__ import annotations

import logging
import os

import pg_support
import pytest
from pg_support import DatabasePerTest, template_database
from sqlalchemy.exc import OperationalError

SERVER_URL = "postgresql+psycopg://user:pw@127.0.0.1:5432/postgres"
TEMPLATE = "template_x"


class _FakeConn:
    def __init__(self, engine: _FakeEngine):
        self._engine = engine

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement):
        sql = str(statement)
        if self._engine.fail_on and self._engine.fail_on in sql:
            raise OperationalError(sql, {}, Exception("lock timeout"))
        self._engine.executed.append(sql)


class _FakeEngine:
    def __init__(self, fail_on: str = ""):
        self.fail_on = fail_on
        self.executed: list[str] = []
        self.disposed = False

    def connect(self):
        return _FakeConn(self)

    def dispose(self):
        self.disposed = True


@pytest.fixture
def engines(monkeypatch):
    """Every create_engine call in pg_support returns a recording fake; `fail_on` makes matching SQL raise."""
    made: list[_FakeEngine] = []
    state = {"fail_on": ""}

    def fake_create_engine(url, **kwargs):
        engine = _FakeEngine(state["fail_on"])
        made.append(engine)
        return engine

    monkeypatch.setattr(pg_support, "create_engine", fake_create_engine)
    return made, state


def test_drop_without_created_database_opens_no_connection(engines):
    made, _ = engines
    DatabasePerTest(SERVER_URL, TEMPLATE).drop()
    assert made == []


def test_drop_removes_the_created_database(engines, monkeypatch):
    made, _ = engines
    monkeypatch.delenv(pg_support.config.DB_URL_ENV, raising=False)
    db = DatabasePerTest(SERVER_URL, TEMPLATE)
    url = db()
    assert url == f"postgresql+psycopg://user:pw@127.0.0.1:5432/{db._name}"
    assert db() == url  # created once
    assert [e.executed for e in made] == [[f"CREATE DATABASE {db._name} TEMPLATE {TEMPLATE}"]]
    db.drop()
    drop_engine = made[-1]
    assert drop_engine.executed == [
        f"SET lock_timeout = {pg_support.DROP_LOCK_TIMEOUT_MS}",
        f"DROP DATABASE IF EXISTS {db._name} WITH (FORCE)",
    ]
    assert drop_engine.disposed


def test_failed_drop_is_logged_and_does_not_raise(engines, monkeypatch, caplog):
    made, state = engines
    monkeypatch.delenv(pg_support.config.DB_URL_ENV, raising=False)
    db = DatabasePerTest(SERVER_URL, TEMPLATE)
    db()
    state["fail_on"] = "DROP DATABASE"
    with caplog.at_level(logging.WARNING, logger=pg_support.__name__):
        db.drop()
    assert db._name in caplog.text
    assert made[-1].disposed


def test_database_counts_as_created_even_if_url_rendering_fails(engines, monkeypatch):
    made, _ = engines
    monkeypatch.delenv(pg_support.config.DB_URL_ENV, raising=False)

    def broken_make_url(url):
        raise ValueError("bad url")

    monkeypatch.setattr(pg_support, "make_url", broken_make_url)
    db = DatabasePerTest(SERVER_URL, TEMPLATE)
    with pytest.raises(ValueError):
        db()
    db.drop()
    assert made[-1].executed[-1] == f"DROP DATABASE IF EXISTS {db._name} WITH (FORCE)"


def test_own_database_url_of_a_test_wins(engines, monkeypatch):
    made, _ = engines
    monkeypatch.setenv(pg_support.config.DB_URL_ENV, "sqlite:///own.db")
    monkeypatch.setattr(pg_support.config, "db_url", lambda: os.environ[pg_support.config.DB_URL_ENV])
    assert DatabasePerTest(SERVER_URL, TEMPLATE)() == "sqlite:///own.db"
    assert made == []


def test_template_is_dropped_when_its_migration_fails(engines, monkeypatch):
    made, _ = engines

    def broken_migrate(engine):
        raise RuntimeError("migration failed")

    monkeypatch.setattr("fabrikant.runstore_sql.migrate", broken_migrate)
    with pytest.raises(RuntimeError, match="migration failed"), template_database(SERVER_URL):
        pass
    created = made[0].executed[0].removeprefix("CREATE DATABASE ")
    assert made[-1].executed[-1] == f"DROP DATABASE IF EXISTS {created} WITH (FORCE)"
