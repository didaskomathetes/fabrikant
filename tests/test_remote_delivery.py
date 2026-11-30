"""Result delivery port, local-directory adapter, and the commands the server runs in the run pod (ADR 0073)."""

from __future__ import annotations

import base64
import io
import json
import subprocess
from pathlib import Path

import pytest

from fabrikant.remote import agentctl, delivery
from fabrikant.remote.delivery import DeliveryError, DirectoryDelivery, FileChunk, Part, PartKind
from fabrikant.remote.paths import IoPaths


def test_parts_are_numbered_and_fetched_after_a_cursor(tmp_path):
    outbox = DirectoryDelivery(tmp_path / "out")
    assert outbox.fetch(0).parts == ()
    outbox.publish(PartKind.LOG, b"one")
    outbox.publish(PartKind.RECORD, b"two")

    first = outbox.fetch(0)
    assert [(p.seq, p.kind, p.data) for p in first.parts] == [(1, PartKind.LOG, b"one"), (2, PartKind.RECORD, b"two")]
    assert first.completion is None and not first.more
    assert [p.seq for p in outbox.fetch(1).parts] == [2]
    assert outbox.fetch(1) == outbox.fetch(1), "fetching again returns the same"


def test_completion_marker_comes_last_and_closes_the_delivery(tmp_path):
    outbox = DirectoryDelivery(tmp_path)
    outbox.publish(PartKind.LOG, b"x")
    outbox.complete("broken setup")

    done = outbox.fetch(1)
    assert done.completion == delivery.Completion(1, "broken setup")
    with pytest.raises(DeliveryError, match="complete"):
        outbox.publish(PartKind.LOG, b"late")


def test_large_deliveries_are_paged_and_the_marker_waits(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, "MAX_FETCH_BYTES", 10)
    outbox = DirectoryDelivery(tmp_path)
    for _ in range(3):
        outbox.publish(PartKind.LOG, b"123456")
    outbox.complete()

    page = outbox.fetch(0)
    assert [p.seq for p in page.parts] == [1] and page.more and page.completion is None
    assert outbox.fetch(2).completion is not None


def test_too_large_part_and_broken_marker(tmp_path):
    outbox = DirectoryDelivery(tmp_path)
    with pytest.raises(DeliveryError, match="too large"):
        outbox.publish(PartKind.LOG, b"x" * (delivery.MAX_PART_BYTES + 1))
    (tmp_path / delivery.COMPLETE_NAME).write_text("{}")
    with pytest.raises(DeliveryError, match="marker"):
        outbox.fetch(0)


def test_wire_formats():
    part = Part(3, PartKind.FILE, b"\x00\xff")
    assert Part.from_wire(part.to_wire()) == part
    chunk = FileChunk("r.bundle", 5, b"a\nb")
    assert FileChunk.decode(chunk.encode()) == chunk
    for raw in (b"no header", b'{"name": "x"}\n', b'{"name": "x", "offset": -1}\n'):
        with pytest.raises(DeliveryError):
            FileChunk.decode(raw)
    with pytest.raises(DeliveryError):
        Part.from_wire({"seq": 1, "kind": "nope", "data": ""})


def _ctl(paths: IoPaths, *argv: str, stdin: bytes = b"") -> tuple[int, str]:
    out = io.StringIO()
    return agentctl.run(list(argv), paths, io.BytesIO(stdin), out), out.getvalue()


def test_agentctl_put_appends_and_poll_reports(tmp_path):
    paths = IoPaths(tmp_path)
    for chunk in (b"hello ", b"world"):
        encoded = base64.b64encode(chunk)
        assert _ctl(paths, "put", "inbox/f", str(len(encoded)), stdin=encoded + b"ignored")[0] == 0
    assert base64.b64decode(_ctl(paths, "get", "inbox/f", "0", "100")[1]) == b"hello world"
    assert _ctl(paths, "has", "inbox/f")[0] == 0 and _ctl(paths, "has", "inbox/g")[0] == 1
    assert _ctl(paths, "touch", "sandbox/s-1/ready")[0] == 0

    DirectoryDelivery(paths.outbox).publish(PartKind.LOG, b"x")
    answer = json.loads(_ctl(paths, "poll", "0")[1])
    assert answer["parts"][0]["seq"] == 1 and answer["complete"] is None
    assert answer["sandboxes"] == [{"session": "s-1", "ready": True, "cancelled": False}]
    DirectoryDelivery(paths.outbox).complete()
    assert json.loads(_ctl(paths, "poll", "1")[1])["complete"] == {"parts": 1, "error": ""}


@pytest.mark.parametrize(
    "argv",
    [
        ["touch", "../escape"],
        ["get", "/etc/passwd", "0", "10"],
        ["put", "f", "8"],
        ["put", "f", "many"],
        ["get", "missing", "0", "10"],
        ["unknown"],
        [],
    ],
)
def test_agentctl_rejects_bad_commands(tmp_path, argv):
    assert _ctl(IoPaths(tmp_path / "io"), *argv, stdin=b"abc")[0] == 2
    assert not (tmp_path / "escape").exists()


def test_agentctl_command_starts_without_the_package(tmp_path):
    """The command the server execs imports `remote` alone: polling must not load the engine."""
    probe = "import sys;sys.argv=['-c','touch','m'];"
    code = probe + agentctl.COMMAND[-1].replace("sys.exit(main())", "main();print('fabrikant.engine' in sys.modules)")
    done = subprocess.run(
        [Path(__import__("sys").executable), "-I", "-c", code],
        env={"FABRIKANT_IO_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == "False"
    assert (tmp_path / "m").is_file()


def test_io_paths_from_env():
    assert IoPaths.from_env({}).root == Path("/io")
    assert IoPaths.from_env({"FABRIKANT_IO_DIR": "/x"}).outbox == Path("/x/outbox")
