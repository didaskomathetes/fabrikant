"""Run the SQL-backend tests against PostgreSQL instead of SQLite (CI job ``postgres``).

Set ``FABRIKANT_TEST_DB_URL`` to a throwaway database, e.g.
``postgresql+psycopg://postgres:postgres@127.0.0.1:5432/postgres``. Every test that falls back to the
default DB URL gets its own schema there, created on first use and dropped after the test (:meth:`SchemaPerTest.drop`).
Left behind, thousands of schemas fill PostgreSQL's shared statistics (one entry per table) until the server
can no longer grow its dynamic shared memory and crashes."""

from __future__ import annotations

import logging
import os
import threading
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from fabrikant import config

TEST_DB_URL_ENV = "FABRIKANT_TEST_DB_URL"
TEST_DB_URL = os.environ.get(TEST_DB_URL_ENV, "")
#: How long (milliseconds) the teardown waits for a lock on the test's schema: a connection that a test left in a
#: transaction must not hang the suite (the schema then stays; it is a throwaway database).
DROP_LOCK_TIMEOUT_MS = 2000

_logger = logging.getLogger(__name__)

sqlite_only = pytest.mark.skipif(bool(TEST_DB_URL), reason=f"SQLite-specific ({TEST_DB_URL_ENV} is set)")


class SchemaPerTest:
    """Replacement for ``config.db_url``: the default DB is a schema of its own in ``server_url``."""

    def __init__(self, server_url: str):
        self._server_url = server_url
        self._schema = f"t_{uuid.uuid4().hex}"
        self._url = ""
        self._created = False  # set right after CREATE SCHEMA: drop() must not depend on the URL rendering
        self._lock = threading.Lock()  # runs of one test resolve the URL from several threads
        self._default_url = config.db_url

    def __call__(self) -> str:
        if os.environ.get(config.DB_URL_ENV):  # the test chose a database itself
            return self._default_url()
        with self._lock:
            if not self._url:
                self._url = self._create_schema()
        return self._url

    def _create_schema(self) -> str:
        engine = create_engine(self._server_url, isolation_level="AUTOCOMMIT")
        try:
            with engine.connect() as conn:
                conn.execute(text(f"CREATE SCHEMA {self._schema}"))
            self._created = True
        finally:
            engine.dispose()
        url = make_url(self._server_url).update_query_dict({"options": f"-csearch_path={self._schema}"})
        return url.render_as_string(hide_password=False)

    def drop(self) -> None:
        """Drop the test's schema if it was created.

        Teardown runs after the test, but a thread the test leaked could still be creating the schema, so the
        flag is read under the lock. A failed drop leaves the schema behind and logs a warning: the database is
        a throwaway one, and the warning keeps a recurring failure (and the shared-memory crash it leads to)
        visible in the CI log."""
        with self._lock:
            if not self._created:
                return
        engine = create_engine(self._server_url, isolation_level="AUTOCOMMIT")
        try:
            with engine.connect() as conn:
                conn.execute(text(f"SET lock_timeout = {DROP_LOCK_TIMEOUT_MS}"))
                conn.execute(text(f"DROP SCHEMA IF EXISTS {self._schema} CASCADE"))
        except SQLAlchemyError as e:
            _logger.warning("could not drop test schema %s, it stays behind: %s", self._schema, e)
        finally:
            engine.dispose()
