"""Shared legacy-file import guard (pause states, branch overrides)."""

from __future__ import annotations

import threading
import time

from fabrikant.legacy_import import import_legacy_files


def test_concurrent_first_use_imports_once_and_renames_once(tmp_path):
    legacy = tmp_path / "legacy.json"
    legacy.write_text("{}")
    calls: list[str] = []

    def importer(path):
        calls.append(path.name)
        time.sleep(0.05)  # widen the window in which a second thread would also pass the unlocked check

    imported: set = set()
    lock = threading.Lock()
    threads = [
        threading.Thread(target=import_legacy_files, args=(imported, lock, [(legacy, importer)])) for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert calls == ["legacy.json"]
    assert (tmp_path / "legacy.json.migrated").is_file() and not legacy.exists()
