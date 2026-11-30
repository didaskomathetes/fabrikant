"""The run pod's entry point, in process (the launcher tests run it as a real subprocess)."""

from __future__ import annotations

import subprocess
import threading
import time

import pytest

from fabrikant import config, spec_sources
from fabrikant.launcher import RunRequest
from fabrikant.remote import runinput, worker
from fabrikant.remote.delivery import DirectoryDelivery, PartKind
from fabrikant.remote.paths import IoPaths


@pytest.fixture
def pod(tmp_path, monkeypatch, runs_dir):
    """The environment of a run pod: empty home, exchange directory, short timeouts."""
    home = tmp_path / "home"
    monkeypatch.setattr(config, "FABRIKANT_HOME", home)
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "BUNDLED_PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "REGISTRY_FILE", home / "state" / "registered.json")
    monkeypatch.delenv(config.PROJECTS_PATH_ENV, raising=False)
    monkeypatch.setenv("FABRIKANT_IO_DIR", str(tmp_path / "io"))
    monkeypatch.setenv(worker.INPUT_TIMEOUT_ENV, "5")
    monkeypatch.setenv(worker.RETENTION_ENV, "5")
    monkeypatch.setenv(worker.INTERVAL_ENV, "0.05")
    assert spec_sources.search_dirs()[0] == home / "projects"
    return IoPaths(tmp_path / "io")


def _repo(path):
    origin = path.parent / "origin.git"
    for args in (
        ["init", "-q", "--bare", "-b", "main", str(origin)],
        ["clone", "-q", str(origin), str(path)],
        ["-C", str(path), "config", "user.name", "t"],
        ["-C", str(path), "config", "user.email", "t@example.com"],
        ["-C", str(path), "commit", "-q", "--allow-empty", "-m", "init"],
        ["-C", str(path), "push", "-q", "origin", "HEAD:main"],
    ):
        subprocess.run(["git", *args], check=True, capture_output=True)


def _deliver(pod: IoPaths, tmp_path, loop: dict) -> None:
    root = tmp_path / "server-repo"
    _repo(root)
    spec = {"name": "demo", "root": str(root), "repo": {"branch": "main"}, "loops": {"l": loop}}
    pod.input_archive.parent.mkdir(parents=True)
    runinput.pack(spec, RunRequest("demo", "l", run_id="r-w"), pod.input_archive)
    pod.start_marker.touch()


def _acknowledge(pod: IoPaths) -> threading.Thread:
    def run() -> None:
        deadline = time.monotonic() + 30
        while DirectoryDelivery(pod.outbox).completion() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        pod.ack_marker.touch()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_worker_runs_publishes_and_completes(pod, tmp_path):
    _deliver(pod, tmp_path, {"steps": [{"name": "w", "type": "shell", "cmd": "sleep 0.3; echo hi > out.txt"}]})
    thread = _acknowledge(pod)

    assert worker.main() == 0
    thread.join()

    delivery = DirectoryDelivery(pod.outbox).fetch(0)
    assert delivery.completion is not None and delivery.completion.error == ""
    kinds = {p.kind for p in delivery.parts}
    assert kinds == {PartKind.RECORD, PartKind.LOG, PartKind.SESSION, PartKind.FILE}
    last_record = [p for p in delivery.parts if p.kind is PartKind.RECORD][-1]
    assert b'"status": "pass"' in last_record.data


def test_worker_reports_a_run_that_cannot_start(pod, tmp_path, monkeypatch):
    pod.input_archive.parent.mkdir(parents=True)
    pod.input_archive.write_bytes(b"not an archive")
    pod.start_marker.touch()
    monkeypatch.setenv(worker.RETENTION_ENV, "0.1")

    assert worker.main() == 1, "nobody acknowledged"

    completion = DirectoryDelivery(pod.outbox).completion()
    assert completion is not None and "ReadError" in completion.error


def test_worker_gives_up_without_input(pod, monkeypatch):
    monkeypatch.setenv(worker.INPUT_TIMEOUT_ENV, "0.1")
    assert worker.main() == 1
    assert DirectoryDelivery(pod.outbox).completion() is None
