"""Tests for the shared atomic file write helper."""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from fabrikant import atomicfile
from fabrikant.atomicfile import write_atomic


def test_write_text_and_bytes_and_create_parents(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "state.json"
    write_atomic(target, "hello\n")
    assert target.read_text(encoding="utf-8") == "hello\n"
    write_atomic(target, b"\x00\xffbytes")
    assert target.read_bytes() == b"\x00\xffbytes"
    assert [p.name for p in target.parent.iterdir()] == ["state.json"]


def test_explicit_mode_for_first_write(tmp_path: Path) -> None:
    old = os.umask(0o077)
    try:
        secret = tmp_path / "secret"
        public = tmp_path / "public"
        write_atomic(secret, "x", mode=0o600)
        write_atomic(public, "x", mode=0o644)
        assert secret.stat().st_mode & 0o777 == 0o600
        assert public.stat().st_mode & 0o777 == 0o644
        default = tmp_path / "default"
        write_atomic(default, "x")
        assert default.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(old)


def test_default_mode_follows_umask(tmp_path: Path) -> None:
    old = os.umask(0o022)
    try:
        target = tmp_path / "default"
        write_atomic(target, "x")
        assert target.stat().st_mode & 0o777 == 0o644
    finally:
        os.umask(old)


def test_fsync_before_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def fake_fsync(fd: int) -> None:
        calls.append("fsync")
        real_fsync(fd)

    def fake_replace(src: str, dst: Path) -> None:
        calls.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(atomicfile.os, "fsync", fake_fsync)
    monkeypatch.setattr(atomicfile.os, "replace", fake_replace)
    write_atomic(tmp_path / "f", "data", fsync=True)
    assert calls == ["fsync", "replace"]


def test_failed_write_keeps_old_file_and_cleans_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "state"
    write_atomic(target, "old")

    def fail_replace(src: str, dst: Path) -> None:
        raise OSError("boom")

    monkeypatch.setattr(atomicfile.os, "replace", fail_replace)
    with pytest.raises(OSError, match="boom"):
        write_atomic(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["state"]


def test_unique_name_collision_retried_and_exhausted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class FixedUuid:
        hex = "same"

    monkeypatch.setattr(atomicfile.uuid, "uuid4", lambda: FixedUuid())
    target = tmp_path / "state"
    target.write_text("old", encoding="utf-8")
    tmp_path.joinpath(".state.same.tmp").write_text("taken", encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_atomic(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert sorted(p.name for p in tmp_path.iterdir()) == [".state.same.tmp", "state"]


def test_fchmod_error_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_fchmod(fd: int, mode: int) -> None:
        raise OSError("chmod failed")

    monkeypatch.setattr(atomicfile.os, "fchmod", fail_fchmod)
    target = tmp_path / "state"
    with pytest.raises(OSError, match="chmod failed"):
        write_atomic(target, "new", mode=0o600)
    assert list(tmp_path.iterdir()) == []


def test_concurrent_writers_leave_one_complete_version(tmp_path: Path) -> None:
    target = tmp_path / "shared"
    versions = [bytes([i]) * 200_000 for i in range(8)]
    errors: list[BaseException] = []

    def writer(data: bytes) -> None:
        try:
            for _ in range(10):
                write_atomic(target, data)
        except BaseException as e:  # pragma: no cover - failure reporting
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(v,)) for v in versions]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert target.read_bytes() in versions
    assert [p.name for p in tmp_path.iterdir()] == ["shared"]
