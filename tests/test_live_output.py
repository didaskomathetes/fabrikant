"""Live command output streaming into the run log (ADR 0075/0083): line buffering and chunk-safe redaction."""

from __future__ import annotations

import pytest

from fabrikant.live_output import LiveOutput
from fabrikant.secrets import REDACTED, register_secret, unregister_secret


@pytest.fixture
def secret():
    value = "live-secret-value-123456"
    register_secret(value)
    try:
        yield value
    finally:
        unregister_secret(value)


def test_complete_lines_are_emitted_per_stream():
    out: list[str] = []
    live = LiveOutput(out.append)
    live.feed("stdout", b"one\ntw")
    assert out == ["one"]
    live.feed("stdout", b"o\n")
    live.feed("stderr", "err\n")
    live.flush()
    assert out == ["one", "two", "err"]


def test_split_secret_never_reaches_the_callback_even_for_a_moment(secret):
    out: list[str] = []
    live = LiveOutput(out.append)
    live.feed("stdout", f"before {secret[:8]}".encode())
    live.feed("stdout", f"{secret[8:]}\n".encode())
    assert out == [f"before {REDACTED}"]
    assert all(secret[:8] not in line for line in out)


def test_secret_containing_newline_spanning_chunks_is_masked(secret):
    value = f"{secret}\nsecond-line"
    register_secret(value)
    try:
        out: list[str] = []
        live = LiveOutput(out.append)
        split = len(secret) + 1
        live.feed("stdout", f"start {value[:split]}".encode())
        assert out == []
        live.feed("stdout", f"{value[split:]}\nend\n".encode())
        assert all(value[:10] not in line for line in out)
        assert any(REDACTED in line for line in out)
        assert out[-1] == "end"
    finally:
        unregister_secret(value)


def test_flush_emits_partial_line_and_masks_a_partial_secret_prefix(secret):
    out: list[str] = []
    live = LiveOutput(out.append)
    live.feed("stdout", f"done {secret[:10]}".encode())
    assert out == []
    live.flush()
    assert len(out) == 1
    assert secret[:10] not in out[0] and REDACTED in out[0]
    live.feed("stdout", b"after-close\n")
    live.flush()
    assert len(out) == 1


def test_utf8_split_across_bytes_is_decoded_once():
    out: list[str] = []
    live = LiveOutput(out.append)
    data = "héllo\n".encode()
    live.feed("stdout", data[:2])
    live.feed("stdout", data[2:])
    assert out == ["héllo"]


def test_no_emitter_is_a_noop():
    live = LiveOutput(None)
    live.feed("stdout", b"ignored\n")
    live.flush()


def test_stdout_and_stderr_locking_is_safe_under_threads():
    out: list[str] = []
    live = LiveOutput(out.append)
    import threading

    threads = [
        threading.Thread(target=lambda i=i: [live.feed("stdout", f"line-{i}-{j}\n".encode()) for j in range(20)])
        for i in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    live.flush()
    assert len(out) == 80
