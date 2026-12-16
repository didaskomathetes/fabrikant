"""Tests for process logging setup at the composition root (ADR 0091 decision 6, #18)."""

from __future__ import annotations

import io
import json
import logging

import pytest

from fabrikant import logsetup


@pytest.fixture
def root_restore():
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield root
    root.handlers[:] = handlers
    root.setLevel(level)


def test_json_default_on_stream(root_restore):
    buf = io.StringIO()
    logsetup.configure_logging({}, stream=buf)
    assert root_restore.level == logging.INFO
    logging.getLogger("fabrikant.x").warning("hello %s", "world")
    line = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert line["message"] == "hello world"
    assert line["level"] == "warning"
    assert line["kind"] == logsetup.PROCESS_LOG_KIND
    assert line["attributes"]["logger"] == "fabrikant.x"


def test_text_format_level_and_idempotent(root_restore):
    buf = io.StringIO()
    logsetup.configure_logging({logsetup.LOG_LEVEL_ENV: "debug", logsetup.LOG_FORMAT_ENV: "text"}, stream=buf)
    logsetup.configure_logging({logsetup.LOG_LEVEL_ENV: "debug", logsetup.LOG_FORMAT_ENV: "text"}, stream=buf)
    ours = [h for h in root_restore.handlers if getattr(h, logsetup._HANDLER_MARK, False)]
    assert len(ours) == 1
    assert root_restore.level == logging.DEBUG
    logging.getLogger("fabrikant.y").debug("dbg")
    assert buf.getvalue().count("DEBUG fabrikant.y: dbg") == 1


def test_unknown_level_falls_back_and_default_stream_is_stderr(root_restore, capsys):
    handler = logsetup.configure_logging({logsetup.LOG_LEVEL_ENV: "nope"})
    assert root_restore.level == logging.INFO
    assert isinstance(handler, logsetup._StderrHandler)
    logging.getLogger("fabrikant.e").warning("to stderr")
    assert "to stderr" in capsys.readouterr().err


def test_secrets_are_redacted(monkeypatch, root_restore):
    monkeypatch.setattr("fabrikant.secrets._cached_secrets", lambda: ["hunter2"])
    for fmt in ("json", "text"):
        buf = io.StringIO()
        logsetup.configure_logging({logsetup.LOG_FORMAT_ENV: fmt}, stream=buf)
        logging.getLogger("fabrikant.z").error("token hunter2")
        assert "hunter2" not in buf.getvalue() and "[REDACTED]" in buf.getvalue()


def test_record_event_levels_and_exception():
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        import sys

        exc = sys.exc_info()
    rec = logging.LogRecord("n", logging.CRITICAL, "p", 1, "m", None, exc)
    event = logsetup.record_event(rec)
    assert event.level.value == "error"
    assert "RuntimeError: boom" in event.attributes["exc"]
    for levelno, expected in ((5, "debug"), (logging.DEBUG, "debug"), (logging.INFO, "info"), (25, "info")):
        assert logsetup._event_level(levelno).value == expected


def test_formatting_never_queries_the_secret_sources(monkeypatch, root_restore):
    """A store logs while it opens or migrates: formatting must not consult the store-backed sources."""
    from fabrikant import secrets

    def store_lookup():
        raise AssertionError("store queried while formatting a log record")

    monkeypatch.setattr(secrets, "_sources", [store_lookup])
    for fmt in ("json", "text"):
        buf = io.StringIO()
        logsetup.configure_logging({logsetup.LOG_FORMAT_ENV: fmt}, stream=buf)
        logging.getLogger("fabrikant.store").info("migrating")
        assert "migrating" in buf.getvalue()


def test_stderr_handler_ignores_stream_assignment():
    handler = logsetup._StderrHandler()
    handler.stream = io.StringIO()
    assert handler.stream is __import__("sys").stderr
