"""Live command output streaming into the run log (ADR 0075/0083): line buffering and chunk-safe redaction."""

from __future__ import annotations

import pytest

from fabrikant import live_output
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
    first_line = "multiline-secret-987654"
    value = f"{first_line}\nsecond-line"
    register_secret(value)
    try:
        out: list[str] = []
        live = LiveOutput(out.append)
        split = len(first_line) + 1
        live.feed("stdout", f"start {value[:split]}".encode())
        assert out == []
        live.feed("stdout", f"{value[split:]}\nend\n".encode())
        assert all(value[:10] not in line for line in out)
        assert any(REDACTED in line for line in out)
        assert out[-1].splitlines()[-1] == "end"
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


def test_flush_redacts_secret_whose_suffix_is_its_own_prefix():
    value = "abcdefgXa"
    register_secret(value)
    try:
        out: list[str] = []
        live = LiveOutput(out.append)
        live.feed("stdout", f"tail {value}".encode())
        live.flush()
        assert out == [f"tail {REDACTED}"]
        assert value[:8] not in out[0]
    finally:
        unregister_secret(value)


def test_flush_redacts_secret_whose_suffix_is_another_secrets_prefix():
    value = "abcdefgXg"
    token = "ghp_" + "a" * 20
    register_secret(value)
    register_secret(token)
    try:
        out: list[str] = []
        live = LiveOutput(out.append)
        live.feed("stdout", f"tail {value}".encode())
        live.flush()
        assert out == [f"tail {REDACTED}"]
        assert value[:8] not in out[0]
    finally:
        unregister_secret(value)
        unregister_secret(token)


def test_feed_redacts_multiline_secret_whose_suffix_is_a_prefix_of_itself():
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\nbody-line\n-----END OPENSSH PRIVATE KEY-----"
    register_secret(key)
    try:
        out: list[str] = []
        live = LiveOutput(out.append)
        live.feed("stdout", key.encode())
        assert out == []
        live.feed("stdout", b"\n")
        assert out == [REDACTED]
    finally:
        unregister_secret(key)


def test_flush_does_not_mask_ordinary_text_ending_in_a_short_secret_prefix():
    token = "ghp_" + "a" * 20
    register_secret(token)
    try:
        out: list[str] = []
        live = LiveOutput(out.append)
        live.feed("stdout", b"still processing")
        live.feed("stderr", b"branch gh")
        live.flush()
        assert out == ["still processing", "branch gh"]
    finally:
        unregister_secret(token)


def test_feed_redacts_split_long_secret_starting_with_a_shorter_secret():
    short, long = "abcdefgh", "abcdefghSECRETTAIL"
    register_secret(short)
    register_secret(long)
    try:
        out: list[str] = []
        live = LiveOutput(out.append)
        live.feed("stdout", b"abcdefghSEC")
        assert out == []
        live.feed("stdout", b"RETTAIL\n")
        assert out == [REDACTED]
    finally:
        unregister_secret(short)
        unregister_secret(long)


def test_flush_redacts_split_long_secret_starting_with_a_shorter_secret():
    short, long = "abcdefgh", "abcdefghSECRETTAIL"
    register_secret(short)
    register_secret(long)
    try:
        out: list[str] = []
        live = LiveOutput(out.append)
        live.feed("stdout", b"done abcdefghSEC")
        live.flush()
        assert out == [f"done {REDACTED}"]
    finally:
        unregister_secret(short)
        unregister_secret(long)


def test_a_long_line_is_redacted_once_not_again_with_every_chunk(monkeypatch):
    seen: list[int] = []
    redact = live_output._redact
    monkeypatch.setattr(live_output, "_redact", lambda text, secrets: seen.append(len(text)) or redact(text, secrets))
    out: list[str] = []
    live = LiveOutput(out.append)
    for _ in range(50):
        live.feed("stdout", b"x" * 100)
    live.flush()
    assert out == ["x" * 5000]
    assert sum(seen) == 5000
