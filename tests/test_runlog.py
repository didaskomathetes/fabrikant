"""Run log port (ADR 0083): one contract suite for the file and database adapters.

Both adapters must behave identically (the file adapter byte for byte as before the port): append bytes,
read from a byte offset (bounded or not), existence and whole-log text, the size cap, invalid ids and
``close``. The database adapter runs on the conftest store — SQLite locally, PostgreSQL in CI. Live
streaming and ``get_run_log`` read through the port, so they are exercised against the database store too.
"""

from __future__ import annotations

import pytest
from helpers import put_run

from fabrikant import runartifacts, runlog, stream
from fabrikant.runs import get_run, get_run_log, get_run_log_path, run_log_exists

PROJECT = "demo"
RID = "20261214T000000Z-log"


@pytest.fixture(params=[runlog.StoreName.FILE, runlog.StoreName.DATABASE])
def log(request, runs_dir, monkeypatch) -> runlog.RunLogStore:
    """Each adapter of the run log port, as the installation's configured store."""
    monkeypatch.setenv(runlog.STORE_ENV, request.param.value)
    return runlog.configured_store()


def test_append_and_read_from_offset(log):
    assert log.append(PROJECT, RID, b"one\n") == 4
    assert log.append_text(PROJECT, RID, "twö\n") == 9  # the accented char is two UTF-8 bytes
    assert log.read_from(PROJECT, RID) == "one\ntwö\n".encode()
    assert log.read_from(PROJECT, RID, offset=4) == "twö\n".encode()
    assert log.read_from(PROJECT, RID, offset=4, limit=2) == b"tw"
    assert log.read_from(PROJECT, RID, offset=99) == b""
    assert log.read_from(PROJECT, RID, offset=-1) == b""


def test_read_text_and_exists(log):
    assert not log.exists(PROJECT, RID)
    assert log.read_text(PROJECT, RID) is None
    log.append_text(PROJECT, RID, "hello\n")
    assert log.exists(PROJECT, RID)
    assert log.exists(None, RID)  # run ids are unique: the project may be omitted on read
    assert not log.exists("other", RID)
    assert log.read_text(PROJECT, RID) == "hello\n"
    assert log.read_text(None, RID) == "hello\n"


def test_missing_and_invalid_reads_are_empty(log):
    assert log.read_from(PROJECT, "nope") == b""
    assert log.read_from("../evil", RID) == b""
    assert log.read_from(PROJECT, "../evil") == b""
    assert log.read_text(PROJECT, "nope") is None
    assert not log.exists(PROJECT, "../evil")
    assert log.read_from(PROJECT, RID, limit=0) == b""


def test_append_rejects_invalid_ids(log):
    with pytest.raises(runlog.RunLogError):
        log.append("../evil", RID, b"x\n")
    with pytest.raises(runlog.RunLogError):
        log.append_text(PROJECT, "a/b", "x\n")


def test_append_empty_creates_an_empty_log(log):
    assert log.append(PROJECT, RID, b"") == 0
    assert log.exists(PROJECT, RID)
    assert log.read_text(PROJECT, RID) == ""


def test_size_cap(log, monkeypatch):
    monkeypatch.setattr(runlog, "MAX_BYTES", 5)
    assert log.append(PROJECT, RID, b"12345") == 5
    with pytest.raises(runlog.RunLogTooLarge):
        log.append(PROJECT, RID, b"6")
    assert log.read_from(PROJECT, RID) == b"12345"  # nothing of the rejected append landed


def test_large_append_spans_chunks(log, monkeypatch):
    monkeypatch.setattr(runlog, "CHUNK_BYTES", 4)
    data = b"0123456789abcdef\n" * 3
    assert log.append(PROJECT, RID, data) == len(data)
    assert log.read_from(PROJECT, RID) == data
    assert log.read_from(PROJECT, RID, offset=7, limit=9) == data[7:16]


def test_database_small_appends_coalesce_into_chunks(monkeypatch):
    """Per-line appends must not become one row each (ADR 0083): they fill the tail chunk, and a
    read from an offset starts at the chunk containing it."""
    import math

    from sqlalchemy import func, select

    from fabrikant.runschema import run_log_chunks
    from fabrikant.runstore import STORE

    monkeypatch.setattr(runlog, "CHUNK_BYTES", 16)
    store = runlog.DatabaseRunLogStore()
    expected = b"".join(f"line {i}\n".encode() for i in range(20))
    for i in range(20):
        store.append(PROJECT, RID, f"line {i}\n".encode())
    assert store.read_from(PROJECT, RID) == expected
    assert store.read_from(PROJECT, RID, offset=17, limit=9) == expected[17:26]
    with STORE.backend().engine.connect() as conn:
        rows = conn.execute(
            select(run_log_chunks.c.start_offset, func.length(run_log_chunks.c.data))
            .where(run_log_chunks.c.run_id == RID)
            .order_by(run_log_chunks.c.seq)
        ).all()
    assert len(rows) == math.ceil(len(expected) / 16)  # coalesced, not 20 rows
    assert [int(r[0]) for r in rows] == [16 * i for i in range(len(rows))]
    assert all(int(r[1]) == 16 for r in rows[:-1])  # only the last chunk may be short


def test_get_run_log_path_resolves_the_configured_store(tmp_path, monkeypatch):
    monkeypatch.setenv(runlog.DIR_ENV, str(tmp_path / "logs"))
    monkeypatch.setenv(runlog.STORE_ENV, "file")
    runlog.configured_store().append_text(PROJECT, RID, "x\n")
    assert get_run_log_path(RID, PROJECT) == tmp_path / "logs" / PROJECT / f"{RID}.log"
    monkeypatch.setenv(runlog.STORE_ENV, "database")
    assert get_run_log_path(RID, PROJECT) is None  # the database adapter has no path


def test_engine_persists_the_run_when_the_log_is_at_the_cap(runs_dir, projects_dir, tmp_path, monkeypatch):
    """RunLogTooLarge in emit must stop appending, not abort the run (ADR 0083): the record is
    still written with its final status instead of staying ``running``."""
    from fabrikant.engine import run_loop

    monkeypatch.setattr(runlog, "MAX_BYTES", 10)
    root = tmp_path / "root-cap"
    root.mkdir()
    (projects_dir / "caprun.fabrikant.yaml").write_text(
        f"name: caprun\nroot: {root}\nloops:\n  s:\n    steps:\n      - name: hi\n        type: shell\n        cmd: echo hi\n"
    )
    rec = run_loop("caprun", "s")
    assert rec["status"] == "pass"
    persisted = get_run(rec["id"], "caprun")
    assert persisted is not None and persisted["status"] == "pass"


def test_close_and_context_manager(log):
    with log as opened:
        opened.append_text(PROJECT, RID, "x\n")
    log.close()  # idempotent, and appends still work afterwards (per-call opens)
    assert log.append_text(PROJECT, RID, "y\n") == 4


def test_file_adapter_path_is_the_pre_port_location(runs_dir):
    store = runlog.FileRunLogStore()
    store.append_text(PROJECT, RID, "line\n")
    assert (runs_dir / PROJECT / f"{RID}.log").read_text(encoding="utf-8") == "line\n"
    assert store.find_path(PROJECT, RID) == runs_dir / PROJECT / f"{RID}.log"
    assert store.find_path(None, RID) == runs_dir / PROJECT / f"{RID}.log"
    assert store.find_path(PROJECT, "nope") is None


def test_database_append_under_other_project_is_rejected():
    put_run(PROJECT, {"id": RID, "project": PROJECT, "loop": "l", "status": "running"})
    store = runlog.DatabaseRunLogStore()
    store.append_text(PROJECT, RID, "a\n")
    with pytest.raises(Exception, match="logged under project"):
        store.append_text("other", RID, "b\n")


def test_configured_store_selection(monkeypatch):
    assert runlog.configured_store_name({}) is runlog.StoreName.FILE
    assert runlog.configured_store_name({runartifacts.KUBERNETES_ENV: "1"}) is runlog.StoreName.DATABASE
    assert runlog.configured_store_name({runlog.STORE_ENV: "database"}) is runlog.StoreName.DATABASE
    assert runlog.configured_store_name({runlog.STORE_ENV: " "}) is runlog.StoreName.FILE
    with pytest.raises(runlog.RunLogError):
        runlog.configured_store_name({runlog.STORE_ENV: "s3"})
    with pytest.raises(runlog.RunLogError):
        runlog.store_for("s3", {})
    assert isinstance(runlog.store_for("file"), runlog.FileRunLogStore)
    assert isinstance(runlog.store_for("database"), runlog.DatabaseRunLogStore)


def test_runlog_dir_env(monkeypatch, tmp_path):
    monkeypatch.setenv(runlog.DIR_ENV, str(tmp_path / "logs"))
    monkeypatch.setenv(runlog.STORE_ENV, "file")
    store = runlog.configured_store()  # the directory comes from the environment
    assert isinstance(store, runlog.FileRunLogStore)
    store.append_text(PROJECT, RID, "z\n")
    assert (tmp_path / "logs" / PROJECT / f"{RID}.log").read_text(encoding="utf-8") == "z\n"


def test_get_run_log_through_the_port(log):
    put_run(PROJECT, {"id": RID, "project": PROJECT, "loop": "l", "status": "pass"})
    log.append_text(PROJECT, RID, "via port\n")
    assert get_run_log(RID, PROJECT) == "via port\n"
    assert get_run_log(RID) == "via port\n"
    assert run_log_exists(RID, PROJECT)
    assert get_run_log("nope", PROJECT) is None


def test_stream_reads_through_the_port(log):
    put_run(PROJECT, {"id": RID, "project": PROJECT, "loop": "l", "status": "pass"})
    log.append_text(PROJECT, RID, "a\nb\n")
    events = list(stream.iter_run_events(RID, PROJECT, sleep=lambda s: None))
    assert '"text": "a\\nb\\n"' in "".join(events)


def test_stream_port_failure_keeps_offset():
    class Broken(runlog.RunLogStore):
        name = runlog.StoreName.FILE

        def append(self, project, run_id, data):
            raise OSError("boom")

        def read_from(self, project, run_id, offset=0, *, limit=None):
            raise OSError("boom")

        def exists(self, project, run_id):
            return False

    assert stream._read_port_chunk_with_offsets(Broken(), PROJECT, RID, 7) == ("", 7, [])


def test_chat_append_through_the_database_port(monkeypatch):
    from fabrikant.chat import _append_run_log

    monkeypatch.setenv(runlog.STORE_ENV, "database")
    _append_run_log(PROJECT, RID, "rejected")
    text = runlog.DatabaseRunLogStore().read_text(PROJECT, RID)
    assert text is not None and text.endswith("rejected\n")


def test_chat_append_redacts_once_at_emit(monkeypatch):
    """The rejection note is human text: a known secret never reaches the stored run log (ADR 0091)."""
    from fabrikant import secrets
    from fabrikant.chat import _append_run_log

    secret = "chat-note-s3cr3t-xyz"
    monkeypatch.setenv(runlog.STORE_ENV, "database")
    secrets.register_secret(secret)
    try:
        _append_run_log(PROJECT, RID, f"rejected: {secret}")
    finally:
        secrets.unregister_secret(secret)
    text = runlog.DatabaseRunLogStore().read_text(PROJECT, RID) or ""
    assert secret not in text
    assert text.endswith("rejected: [REDACTED]\n")


def test_stream_reconnect_offset_through_the_port(log):
    put_run(PROJECT, {"id": RID, "project": PROJECT, "loop": "l", "status": "fail"})
    log.append_text(PROJECT, RID, "a\nb\nc\n")
    events = list(stream.iter_run_events(RID, PROJECT, offset=4, sleep=lambda s: None))
    joined = "".join(events)
    assert '"text": "c\\n"' in joined
    assert '"text": "a' not in joined
