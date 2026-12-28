"""Run the SQL-backend tests against PostgreSQL instead of SQLite (CI job ``postgres``).

Set ``FABRIKANT_TEST_DB_URL`` to a throwaway server whose user may create databases, e.g.
``postgresql+psycopg://postgres:postgres@127.0.0.1:5432/postgres``. Every pytest process (each xdist worker)
migrates one template database (:func:`template_database`). Every test that falls back to the default DB URL
gets a copy of it, created on first use and dropped after the test (:meth:`DatabasePerTest.drop`): a copy takes
a fraction of the time of the migrations, which ``test_runstore_sql`` covers.
Left behind, thousands of databases fill the disk and PostgreSQL's shared statistics (one entry per table)
until the server can no longer grow its dynamic shared memory and crashes."""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from fabrikant import config

TEST_DB_URL_ENV = "FABRIKANT_TEST_DB_URL"
TEST_DB_URL = os.environ.get(TEST_DB_URL_ENV, "")
#: How long (milliseconds) dropping a database waits for a lock: it must not hang the suite (the database then
#: stays; the server is a throwaway one). Connections that a test left open are closed by the drop itself.
DROP_LOCK_TIMEOUT_MS = 2000

_logger = logging.getLogger(__name__)

sqlite_only = pytest.mark.skipif(bool(TEST_DB_URL), reason=f"SQLite-specific ({TEST_DB_URL_ENV} is set)")


def _execute(server_url: str, *statements: str) -> None:
    """Run statements outside a transaction (``CREATE``/``DROP DATABASE`` refuse one) on a connection of their own."""
    engine = create_engine(server_url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            for statement in statements:
                conn.execute(text(statement))
    finally:
        engine.dispose()


def _database_url(server_url: str, name: str) -> str:
    return make_url(server_url).set(database=name).render_as_string(hide_password=False)


def _drop_database(server_url: str, name: str) -> None:
    """Drop a database and close what is still connected to it.

    A failed drop leaves the database behind and logs a warning: the server is a throwaway one, and the warning
    keeps a recurring failure (and the crash it leads to) visible in the CI log."""
    try:
        _execute(
            server_url,
            f"SET lock_timeout = {DROP_LOCK_TIMEOUT_MS}",
            f"DROP DATABASE IF EXISTS {name} WITH (FORCE)",
        )
    except SQLAlchemyError as e:
        _logger.warning("could not drop test database %s, it stays behind: %s", name, e)


@contextlib.contextmanager
def template_database(server_url: str) -> Iterator[str]:
    """Name of a new database migrated to ``head``, dropped at the end.

    Nothing may stay connected to it: PostgreSQL refuses to copy a database that is in use."""
    from fabrikant.runstore_sql import make_engine, migrate

    name = f"template_{uuid.uuid4().hex}"
    _execute(server_url, f"CREATE DATABASE {name}")
    try:
        engine = make_engine(_database_url(server_url, name))
        try:
            migrate(engine)
        finally:
            engine.dispose()
        yield name
    finally:
        _drop_database(server_url, name)


class DatabasePerTest:
    """Replacement for ``config.db_url``: the default DB is a copy of ``template`` on ``server_url``."""

    def __init__(self, server_url: str, template: str):
        self._server_url = server_url
        self._template = template
        self._name = f"t_{uuid.uuid4().hex}"
        self._url = ""
        self._created = False  # set right after CREATE DATABASE: drop() must not depend on the URL rendering
        self._lock = threading.Lock()  # runs of one test resolve the URL from several threads
        self._default_url = config.db_url

    def __call__(self) -> str:
        if os.environ.get(config.DB_URL_ENV):  # the test chose a database itself
            return self._default_url()
        with self._lock:
            if not self._url:
                self._url = self._create()
        return self._url

    def _create(self) -> str:
        _execute(self._server_url, f"CREATE DATABASE {self._name} TEMPLATE {self._template}")
        self._created = True
        return _database_url(self._server_url, self._name)

    def drop(self) -> None:
        """Drop the test's database if it was created.

        Teardown runs after the test, but a thread the test leaked could still be creating the database, so the
        flag is read under the lock."""
        with self._lock:
            if not self._created:
                return
        _drop_database(self._server_url, self._name)
