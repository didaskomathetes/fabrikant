"""Import of delivered results into the run store: idempotent, and the pod's content is untrusted (ADR 0073)."""

from __future__ import annotations

import json

import pytest
from helpers import put_run, stored_run

from fabrikant import config, sessionlog
from fabrikant.failures import FailureKind
from fabrikant.launcher import RunRequest
from fabrikant.remote.delivery import DeliveryError, FileChunk, Part, PartKind
from fabrikant.remote.importer import RunImporter
from fabrikant.runs import CLAIM_KEY_VAR

REQUEST = RunRequest("demo", "build", run_id="r-1", actor="alice", initial_vars={"issue_number": "7"})


@pytest.fixture
def importer(runs_dir):
    made = RunImporter(REQUEST, "abc", "key", max_bytes=100_000)
    made.open()
    return made


def _part(seq: int, kind: PartKind, data) -> Part:
    return Part(seq, kind, data if isinstance(data, bytes) else json.dumps(data).encode())


def _record(status: str, **extra) -> dict:
    steps = [{"name": "s", "type": "shell", "status": "pass" if status == "pass" else "running"}]
    return {"status": status, "steps": steps, **extra}


@pytest.mark.run_stores
def test_identity_stays_the_servers_and_unknown_fields_are_dropped(importer):
    importer.apply(
        _part(
            1,
            PartKind.RECORD,
            _record(
                "pass",
                id="other",
                project="evil",
                loop="x",
                started_by="mallory",
                approved_by="mallory",
                surprise=1,
                vars={"a": "b", CLAIM_KEY_VAR: "issue_number=999"},
            ),
        )
    )
    assert stored_run("r-1", "demo")["status"] == "running", "not finished before the completion marker"
    record = importer.finish()

    stored = stored_run("r-1", "demo")
    assert record["status"] == stored["status"] == "pass"
    assert (stored["loop"], stored["started_by"], stored.get("approved_by")) == ("build", "alice", None)
    assert stored["vars"] == {"a": "b", CLAIM_KEY_VAR: "issue_number=7"}
    assert "surprise" not in stored and stored["finished"]


def test_log_and_events_can_be_imported_again(importer):
    parts = [
        _part(1, PartKind.LOG, {"offset": 0, "text": "one\n"}),
        _part(2, PartKind.LOG, {"offset": 4, "text": "two\n"}),
        _part(
            3,
            PartKind.SESSION,
            {"events": [{"seq": 1, "ts": "t", "kind": "run_start", "data": "{}"}]},
        ),
        _part(4, PartKind.SESSION, {"checkpoints": [{"step_idx": 0, "step_name": "s", "status": "pass"}]}),
        _part(5, PartKind.FILE, FileChunk("r-1-agent.prompt.md", 0, b"prompt").encode()),
    ]
    for part in parts:
        importer.apply(part)
    again = RunImporter(REQUEST, "abc", "key")  # a restarted server fetches from the start
    again.open()
    for part in parts:
        again.apply(part)

    assert (config.RUNS_DIR / "demo" / "r-1.log").read_text() == "one\ntwo\n"
    assert (config.RUNS_DIR / "demo" / "r-1-agent.prompt.md").read_bytes() == b"prompt"
    dump = sessionlog.session_log_dump("r-1")
    assert len(dump["events"]) == 1 and len(dump["checkpoints"]) == 1
    again.apply(_part(6, PartKind.RECORD, _record("pass")))
    again.finish()
    assert [a["kind"] for a in sessionlog.session_log_dump("r-1")["artifacts"]] == ["run-file"]


@pytest.mark.parametrize(
    ("part", "message"),
    [
        (_part(1, PartKind.LOG, {"offset": 10, "text": "x"}), "gap"),
        (_part(1, PartKind.LOG, b"not json"), "invalid log part"),
        (_part(1, PartKind.LOG, {"text": "x"}), "invalid log part"),
        (_part(1, PartKind.RECORD, []), "invalid record part"),
        (_part(1, PartKind.FILE, FileChunk("../r-1.x", 0, b"").encode()), "file name"),
        (_part(1, PartKind.FILE, FileChunk("other.bundle", 0, b"").encode()), "file name"),
        (_part(1, PartKind.FILE, FileChunk("r-1.json", 0, b"").encode()), "file name"),
        (_part(1, PartKind.FILE, FileChunk("r-1.log", 0, b"").encode()), "file name"),
        (_part(1, PartKind.FILE, FileChunk("r-1-a/../x", 0, b"").encode()), "file name"),
        (_part(1, PartKind.FILE, FileChunk("r-1-a\nb", 0, b"").encode()), "file name"),
        (_part(1, PartKind.LOG, b"x" * 100_001), "100000"),
    ],
)
def test_malformed_parts_are_rejected(importer, part, message):
    with pytest.raises(DeliveryError, match=message):
        importer.apply(part)


def test_run_files_may_carry_step_names_with_spaces_and_umlauts(importer):
    importer.apply(_part(1, PartKind.FILE, FileChunk("r-1-Prüfe den Code.prompt.md", 0, b"p").encode()))
    assert (config.RUNS_DIR / "demo" / "r-1-Prüfe den Code.prompt.md").read_bytes() == b"p"


def test_unwritable_record_is_a_delivery_error(importer):
    with pytest.raises(DeliveryError, match="stored"):
        importer.apply(_part(1, PartKind.RECORD, {"status": "pass", "steps": [{"status": "bogus"}]}))


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        ("running", "", "Endstatus"),
        ("pass", "setup failed", "setup failed"),
    ],
)
def test_runs_that_do_not_end_properly_are_errors(importer, status, error, expected):
    importer.apply(_part(1, PartKind.RECORD, _record(status)))
    record = importer.finish(error)
    assert record["status"] == "error"
    assert expected.lower() in record["error"].lower() or "freigabe" in record["error"].lower()
    assert record["steps"][0]["status"] != "running"


def test_a_delivered_needs_approval_record_parks_the_run(importer):
    """ADR 0073 §6 (#302): the pod's human_gate parks the run — no failure, no `finished`."""
    importer.apply(
        _part(
            1,
            PartKind.RECORD,
            _record(
                "needs_approval",
                waiting_step="gate",
                approval={"reason": "criticality", "what": "ADR changed"},
                vars={"human_gate_passed": "true", CLAIM_KEY_VAR: "issue_number=7"},
            ),
        )
    )
    record = importer.finish()
    assert record["status"] == "needs_approval"
    stored = stored_run("r-1", "demo")
    assert stored["status"] == "needs_approval"
    assert stored["waiting_step"] == "gate"
    assert stored["approval"] == {"reason": "criticality", "what": "ADR changed"}
    assert stored["vars"]["human_gate_passed"] == "true"
    assert "finished" not in stored
    if config.run_store_backend() == config.RUN_STORE_JSON:
        with sessionlog._conn_guard:
            row = sessionlog.connect().execute("SELECT status FROM sessions WHERE session_id='r-1'").fetchone()
        assert row is not None and row[0] == "needs_approval"


def test_a_resume_dispatch_imports_a_parked_run(runs_dir):
    """The resume job's first record part flips the parked run to `running` (compare-and-set)."""
    put_run(
        "demo",
        {"id": "r-1", "project": "demo", "loop": "build", "status": "needs_approval", "started": "1", "steps": []},
    )
    request = RunRequest("demo", "build", run_id="r-1", resume_id="r-1", resume_bundle=True)
    importer = RunImporter(request, "", "")
    importer.open()
    assert not importer.ended and importer.record["status"] == "needs_approval"

    importer.apply(_part(1, PartKind.RECORD, _record("running")))
    assert stored_run("r-1", "demo")["status"] == "running"
    importer.apply(_part(2, PartKind.RECORD, _record("pass")))
    importer.finish()
    assert stored_run("r-1", "demo")["status"] == "pass"


def test_a_resume_dispatch_of_a_run_rejected_in_the_meantime_is_lost(runs_dir):
    """Reject while the resume job runs: the reject wins, the pod's parts are dropped."""
    put_run(
        "demo",
        {"id": "r-1", "project": "demo", "loop": "build", "status": "needs_approval", "started": "1", "steps": []},
    )
    request = RunRequest("demo", "build", run_id="r-1", resume_id="r-1", resume_bundle=True)
    importer = RunImporter(request, "", "")
    importer.open()
    from fabrikant.runstore import STORE

    STORE.reject("demo", "r-1", {"id": "r-1", "project": "demo", "loop": "build", "status": "needs_approval"}, "bob")
    importer.apply(_part(1, PartKind.RECORD, _record("running")))
    assert importer.ended
    assert stored_run("r-1", "demo")["status"] == "rejected"


def test_a_stored_needs_approval_run_without_resume_is_not_imported(runs_dir):
    """A normal dispatch of a parked run (duplicate trigger) does not attach to it."""
    put_run(
        "demo",
        {"id": "r-1", "project": "demo", "loop": "build", "status": "needs_approval", "started": "1", "steps": []},
    )
    importer = RunImporter(REQUEST, "", "")
    importer.open()
    assert importer.ended and importer.record["status"] == "needs_approval"


def test_failed_run_keeps_its_class_only_at_the_end(importer):
    importer.apply(_part(1, PartKind.RECORD, _record("fail", failure_kind="outcome")))
    assert "failure_kind" not in stored_run("r-1", "demo")
    assert importer.finish()["failure_kind"] == "outcome"


def test_a_queued_record_becomes_running(runs_dir):
    put_run("demo", {"id": "r-1", "project": "demo", "loop": "build", "status": "queued", "started": "1", "steps": []})
    importer = RunImporter(REQUEST, "", "")
    assert importer.open()["status"] == "running"


def test_a_run_ended_from_outside_is_left_alone(importer):
    from fabrikant.runstore import STORE

    STORE.reap("demo", "r-1", error="stale")
    importer.apply(_part(1, PartKind.RECORD, _record("pass")))
    assert importer.ended
    importer.apply(_part(2, PartKind.LOG, {"offset": 0, "text": "ignored"}))
    assert importer.finish()["error"] == "stale"
    assert importer.fail("again", FailureKind.UNKNOWN)["error"] == "stale"
    assert not importer.log_path.exists()


def test_an_ended_stored_run_is_not_imported(runs_dir):
    put_run("demo", {"id": "r-1", "project": "demo", "loop": "build", "status": "pass", "started": "1", "steps": []})
    importer = RunImporter(REQUEST, "", "")
    importer.open()
    assert importer.ended and importer.record["status"] == "pass"


def test_request_round_trip_and_validation():
    request = RunRequest("p", "l", initial_vars={"issue_number": "3", "issue_body": "secret text"})
    assert RunRequest.from_dict(request.to_dict()) == request
    assert request.dedupe_vars() == {"issue_number": "3"}
    assert request.run_loop_kwargs()["run_id"] is None
    assert request.with_run_id().run_id.endswith("-l")
    with pytest.raises(ValueError, match="unknown"):
        RunRequest.from_dict({"project": "p", "loop": "l", "extra": 1})
    with pytest.raises(ValueError, match="needs"):
        RunRequest.from_dict({"project": "p"})
