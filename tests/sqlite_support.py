"""Fast default database for the SQL-backend tests.

Migrating a fresh SQLite file takes ~0.1 s; every test starts from a copy of one migrated template
instead. The migrations themselves are covered by ``test_runstore_sql``."""

from __future__ import annotations

import os
import shutil
import threading
from pathlib import Path

from fabrikant import config


def build_template(path: Path) -> Path:
    """Create the SQLite database at ``path`` migrated to ``head`` (closed, no WAL file left)."""
    from fabrikant.runstore_sql import make_engine, migrate

    engine = make_engine(f"sqlite:///{path}")
    try:
        migrate(engine)
    finally:
        engine.dispose()
    return path


class SqliteFromTemplate:
    """Replacement for ``config.db_url``: the default database file starts as a copy of ``template``."""

    def __init__(self, template: Path):
        self._template = template
        self._default_url = config.db_url
        self._lock = threading.Lock()

    def __call__(self) -> str:
        target = config.STATE_DIR / config.DB_FILENAME  # at call time: tests move the state dir
        with self._lock:  # runs of one test resolve the URL from several threads
            if not os.environ.get(config.DB_URL_ENV) and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self._template, target)
        return self._default_url()

    def drop(self) -> None:
        """Nothing to drop: the database file lives in the test's tmp directory."""
