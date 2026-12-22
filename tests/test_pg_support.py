"""SchemaPerTest.drop: the per-test PostgreSQL schema is dropped after the test, a failed drop is logged."""

from __future__ import annotations

import logging

import pg_support
import pytest
from pg_support import SchemaPerTest
from sqlalchemy.exc import OperationalError

SERVER_URL = "postgresql+psycopg://user:pw@127.0.0.1:5432/postgres"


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


def test_drop_without_created_schema_opens_no_connection(engines):
    made, _ = engines
    SchemaPerTest(SERVER_URL).drop()
    assert made == []


def test_drop_removes_the_created_schema(engines, monkeypatch):
    made, _ = engines
    monkeypatch.delenv(pg_support.config.DB_URL_ENV, raising=False)
    db = SchemaPerTest(SERVER_URL)
    url = db()
    assert db._schema in url
    db.drop()
    drop_engine = made[-1]
    assert drop_engine.executed == [
        f"SET lock_timeout = {pg_support.DROP_LOCK_TIMEOUT_MS}",
        f"DROP SCHEMA IF EXISTS {db._schema} CASCADE",
    ]
    assert drop_engine.disposed


def test_failed_drop_is_logged_and_does_not_raise(engines, monkeypatch, caplog):
    made, state = engines
    monkeypatch.delenv(pg_support.config.DB_URL_ENV, raising=False)
    db = SchemaPerTest(SERVER_URL)
    db()
    state["fail_on"] = "DROP SCHEMA"
    with caplog.at_level(logging.WARNING, logger=pg_support.__name__):
        db.drop()
    assert db._schema in caplog.text
    assert made[-1].disposed


def test_schema_counts_as_created_even_if_url_rendering_fails(engines, monkeypatch):
    made, _ = engines
    monkeypatch.delenv(pg_support.config.DB_URL_ENV, raising=False)

    def broken_make_url(url):
        raise ValueError("bad url")

    monkeypatch.setattr(pg_support, "make_url", broken_make_url)
    db = SchemaPerTest(SERVER_URL)
    with pytest.raises(ValueError):
        db()
    db.drop()
    assert made[-1].executed[-1] == f"DROP SCHEMA IF EXISTS {db._schema} CASCADE"
