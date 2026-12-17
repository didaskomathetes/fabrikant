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
    assert len(ours) == 2  # the log handler and the alert-tail bridge, not duplicated
    assert root_restore.level == logging.DEBUG
    logging.getLogger("fabrikant.y").debug("dbg")
    assert buf.getvalue().count("DEBUG fabrikant.y: dbg") == 1


def test_unknown_level_falls_back_and_default_stream_is_stderr(root_restore, capsys):
    handler = logsetup.configure_logging({logsetup.LOG_LEVEL_ENV: "nope"})
    assert root_restore.level == logging.INFO
    assert isinstance(handler, logsetup._StderrHandler)
    logging.getLogger("fabrikant.e").warning("to stderr")
    assert "to stderr" in capsys.readouterr().err


def test_unknown_level_falls_back_to_explicit_default_level(root_restore):
    buf = io.StringIO()
    logsetup.configure_logging({logsetup.LOG_LEVEL_ENV: "nope"}, stream=buf, default_level=logsetup.CLI_DEFAULT_LEVEL)
    assert root_restore.level == logging.WARNING
    logging.getLogger("fabrikant.quiet").info("hidden")
    logging.getLogger("fabrikant.quiet").warning("shown")
    assert "hidden" not in buf.getvalue() and "shown" in buf.getvalue()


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
    for levelno, expected in (
        (5, "debug"),
        (logging.DEBUG, "debug"),
        (logging.INFO, "info"),
        (25, "info"),
        (logging.WARNING, "warning"),
        (31, "warning"),
        (39, "warning"),
        (logging.ERROR, "error"),
    ):
        assert logsetup._event_level(levelno).value == expected


@pytest.mark.parametrize("fmt", ("json", "text"))
def test_secret_token_shapes_are_redacted_in_message_arg_and_alert_tail(monkeypatch, root_restore, fmt):
    from fabrikant import observability_live as live
    from fabrikant import secrets
    from fabrikant.observability import EventPipeline

    fbk_token = "fbk_" + "1234567890abcdefghijklmnopqrstuvwxyzABCDEFG"
    sk_token = "sk-" + "test1234567890abcdef"
    tail = live.AlertTailSink()
    monkeypatch.setattr(logsetup, "PROCESS_PIPELINE", EventPipeline([tail], redact=secrets.redact_cached))
    buf = io.StringIO()
    logsetup.configure_logging({logsetup.LOG_FORMAT_ENV: fmt}, stream=buf)
    logger = logging.getLogger("fabrikant.token_shapes")
    logger.error(f"in message: {fbk_token} and {sk_token}")
    logger.error("in arg: %s and %s", fbk_token, sk_token)
    out = buf.getvalue()
    assert fbk_token not in out and sk_token not in out
    assert out.count(secrets.REDACTED) >= 4
    tail_text = json.dumps(tail.tail())
    assert fbk_token not in tail_text and sk_token not in tail_text
    assert tail_text.count(secrets.REDACTED) >= 4


def test_primed_source_snapshot_redacts_process_logs_without_full_redact(monkeypatch, root_restore):
    """The snapshot is primed at the composition root before any formatting; a registered-source secret is
    redacted in a process log line before any full :func:`_redact` call, and formatting never queries it."""
    from fabrikant import secrets

    calls: list[int] = []

    def source():
        calls.append(1)
        return ["source-secret-abc"]

    monkeypatch.setattr(secrets, "_sources", [source])
    monkeypatch.setattr(secrets, "_source_snapshot", [])
    monkeypatch.setattr(secrets, "_redact", lambda _s: pytest.fail("full _redact called"))
    secrets.refresh_source_snapshot()
    assert calls == [1]
    for fmt in ("json", "text"):
        buf = io.StringIO()
        logsetup.configure_logging({logsetup.LOG_FORMAT_ENV: fmt}, stream=buf)
        logging.getLogger("fabrikant.x").warning("leak source-secret-abc")
        out = buf.getvalue()
        assert "source-secret-abc" not in out and "[REDACTED]" in out
    assert calls == [1]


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


def test_warnings_and_errors_reach_the_alert_tail(monkeypatch, root_restore):
    from fabrikant import observability_live as live
    from fabrikant.observability import EventPipeline

    tail = live.AlertTailSink()
    monkeypatch.setattr(logsetup, "PROCESS_PIPELINE", EventPipeline([tail], redact=lambda s: s.replace("pw1", "*")))
    logsetup.configure_logging({}, stream=io.StringIO())
    logging.getLogger("fabrikant.a").info("routine")
    logging.getLogger("fabrikant.a").error("broken pw1")
    assert [(a["message"], a["kind"]) for a in tail.tail()] == [("broken *", logsetup.PROCESS_LOG_KIND)]


def test_bridge_ignores_non_fabrikant_loggers(monkeypatch, root_restore):
    from fabrikant import observability_live as live
    from fabrikant.observability import EventPipeline

    tail = live.AlertTailSink()
    monkeypatch.setattr(logsetup, "PROCESS_PIPELINE", EventPipeline([tail], redact=lambda s: s))
    logsetup.configure_logging({}, stream=io.StringIO())
    logging.getLogger("thirdparty.lib").error("unrelated library failure")
    logging.getLogger("fabrikant.a").error("our failure")
    assert [a["message"] for a in tail.tail()] == ["our failure"]


def test_bridge_drops_reentry_and_never_raises():
    from fabrikant.observability import EventPipeline

    class Logging:
        def handle(self, event):
            logging.getLogger("fabrikant.sink").warning("sink logs while handling")
            seen.append(event.message)

    seen: list[str] = []
    bridge = logsetup.PipelineBridgeHandler(EventPipeline([Logging()]))
    logger = logging.getLogger("fabrikant.bridge_test")
    logger.addHandler(bridge)
    logger.propagate = False
    try:
        logger.warning("outer")
    finally:
        logger.removeHandler(bridge)
        logger.propagate = True
    assert seen == ["outer"]

    class Broken:
        def emit(self, _event):
            raise RuntimeError("pipeline down")

    broken = logsetup.PipelineBridgeHandler(Broken())  # type: ignore[arg-type]
    broken.handleError = lambda record: seen.append("handled")  # type: ignore[method-assign]
    broken.emit(logging.LogRecord("fabrikant.n", logging.ERROR, "p", 1, "m", None, None))
    assert seen[-1] == "handled"


def test_bridge_failure_never_prints_the_raw_record(monkeypatch, capsys):
    class Broken:
        def emit(self, _event):
            raise RuntimeError("pipeline down")

    bridge = logsetup.PipelineBridgeHandler(Broken())  # type: ignore[arg-type]
    record = logging.LogRecord("fabrikant.n", logging.ERROR, "p", 1, "token hunter2", None, None)
    bridge.handleError(record)
    assert "hunter2" not in capsys.readouterr().err
    bridge.emit(record)
    err = capsys.readouterr().err
    assert "hunter2" not in err
    assert logsetup.BRIDGE_ERROR_DIAGNOSTIC in err

    logger = logging.getLogger("fabrikant.bridge_failure_test")
    logger.addHandler(bridge)
    logger.propagate = False
    try:
        logger.error("token hunter2")
    finally:
        logger.removeHandler(bridge)
        logger.propagate = True
    err = capsys.readouterr().err
    assert "hunter2" not in err and logsetup.BRIDGE_ERROR_DIAGNOSTIC in err


@pytest.mark.parametrize("fmt", ("json", "text"))
@pytest.mark.parametrize("use_default_stderr", (False, True))
def test_stream_handler_failure_never_prints_the_raw_record(root_restore, capsys, fmt, use_default_stderr):
    """A malformed log call must not leak its message/args through logging.Handler.handleError."""
    stream = None if use_default_stderr else io.StringIO()
    handler = logsetup.configure_logging({logsetup.LOG_FORMAT_ENV: fmt}, stream=stream)
    logger = logging.getLogger("fabrikant.malformed")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        logger.error("msg-secret %s %s", "arg-secret")
    finally:
        logger.removeHandler(handler)
        logger.propagate = True
    err = capsys.readouterr().err
    assert "msg-secret" not in err and "arg-secret" not in err
    assert logsetup.STREAM_ERROR_DIAGNOSTIC in err
    if stream is not None:
        assert "msg-secret" not in stream.getvalue() and "arg-secret" not in stream.getvalue()


def test_configure_logging_honors_explicit_default_level(root_restore):
    buf = io.StringIO()
    logsetup.configure_logging({}, stream=buf, default_level=logsetup.CLI_DEFAULT_LEVEL)
    assert root_restore.level == logging.WARNING
    logging.getLogger("fabrikant.quiet").info("hidden")
    logging.getLogger("fabrikant.quiet").warning("shown")
    assert "hidden" not in buf.getvalue() and "shown" in buf.getvalue()
    logsetup.configure_logging({logsetup.LOG_LEVEL_ENV: "DEBUG"}, stream=buf, default_level=logsetup.CLI_DEFAULT_LEVEL)
    assert root_restore.level == logging.DEBUG


def test_cli_defaults_to_warning_and_primes_the_snapshot(monkeypatch, root_restore):
    from fabrikant import cli, secrets

    calls: list[int] = []
    monkeypatch.delenv(logsetup.LOG_LEVEL_ENV, raising=False)
    monkeypatch.setattr(secrets, "refresh_source_snapshot", lambda: calls.append(1) or [])
    monkeypatch.setattr(cli, "cmd_list", lambda _args: None)
    cli.main(["list"])
    assert root_restore.level == logging.WARNING
    assert calls == [1]


def test_cli_init_does_not_touch_the_run_store(monkeypatch, root_restore, tmp_path):
    from fabrikant import cli, secrets

    def store_io():
        raise AssertionError("store I/O before the fabrikant home exists")

    monkeypatch.setattr(secrets, "refresh_source_snapshot", store_io)
    cli.main(["init", str(tmp_path / "factory")])


def test_mcp_serve_stdio_configures_logging_redacts_and_primes_snapshot(monkeypatch, root_restore):
    from fabrikant import mcp_server, secrets

    buf = io.StringIO()
    monkeypatch.delenv(logsetup.LOG_LEVEL_ENV, raising=False)
    monkeypatch.setattr(mcp_server, "configure_logging", lambda: logsetup.configure_logging({}, stream=buf))
    monkeypatch.setattr(secrets, "_sources", [lambda: ["mcp-secret-123456"]])
    monkeypatch.setattr(secrets, "_source_snapshot", [])
    monkeypatch.setattr(mcp_server, "reap_orphaned_runs", lambda: ["run-mcp-secret-123456"])

    class FakeServer:
        def run(self, transport):
            pass

    monkeypatch.setattr(mcp_server, "build_server", lambda options: FakeServer())
    monkeypatch.setattr(mcp_server, "_drain_workers", lambda baseline: None)
    mcp_server.serve_stdio(mcp_server.McpOptions())
    assert root_restore.level == logging.INFO
    assert secrets._source_snapshot == ["mcp-secret-123456"]
    out = buf.getvalue()
    assert "mcp-secret-123456" not in out and "run-[REDACTED]" in out
