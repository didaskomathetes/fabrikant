"""Live step and extra-record persistence: running records reach the store while the run is active."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fabrikant import engine, engine_step
from fabrikant.runstore import STORE, RunStoreError
from fabrikant.steprecords import EXTRA_RECORDS_KEY, LIVE_EXTRAS_CTX, ExtraRecord, RecordKind


def _write_two_step_spec(projects_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "live.fabrikant.yaml").write_text(
        "\n".join(
            [
                "name: live",
                f"root: {root}",
                "loops:",
                "  two:",
                "    steps:",
                '      - {name: first, type: shell, cmd: "echo one"}',
                '      - {name: second, type: shell, cmd: "echo two"}',
            ]
        )
        + "\n"
    )


def test_running_and_finished_steps_are_stored_during_a_run(runs_dir, projects_dir, tmp_path, monkeypatch):
    """The overview sees the active step as running and earlier steps as done before the run ends."""
    _write_two_step_spec(projects_dir, tmp_path)
    snapshots = []
    dispatch = engine._dispatch_step

    def spy(ctx, step, emit):
        stored = STORE.get_record("live-run-1", "live")
        snapshots.append((step["name"], [(s["name"], s["status"]) for s in stored["steps"]]))
        return dispatch(ctx, step, emit)

    monkeypatch.setattr(engine, "_dispatch_step", spy)
    rec = engine.run_loop("live", "two", run_id="live-run-1")
    assert rec["status"] == "pass"
    assert snapshots == [
        ("first", [("first", "running")]),
        ("second", [("first", "pass"), ("second", "running")]),
    ]
    stored = STORE.get_record("live-run-1", "live")
    assert [(s["name"], s["status"]) for s in stored["steps"]] == [("first", "pass"), ("second", "pass")]


def test_persist_steps_swallows_store_errors(monkeypatch):
    calls = []

    def fail(project, run_id, fields):
        calls.append((project, run_id, fields))
        raise RunStoreError("store down")

    monkeypatch.setattr(engine, "STORE", SimpleNamespace(update_fields=fail))
    rn: Any = SimpleNamespace(project="p", run_id="r", record={"steps": [{"name": "s", "status": "running"}]})
    engine_step._persist_steps(rn)
    assert calls == [("p", "r", {"steps": [{"name": "s", "status": "running"}]})]


class _FakeLog:
    def __init__(self):
        self.events = []

    def event(self, kind, **fields):
        self.events.append((kind, fields))


def _fake_run(record) -> Any:
    return SimpleNamespace(
        project="p",
        run_id="r",
        record=record,
        emit=lambda _message: None,
        log=_FakeLog(),
    )


def test_live_extras_publishes_placeholders_and_logs_transitions_once(monkeypatch):
    persisted = []
    monkeypatch.setattr(engine_step, "_persist_steps", lambda rn: persisted.append(rn.record["steps"][0]))
    stored = {"name": "stored", "type": "agent", "status": "pass"}
    step_record = {"name": "review", EXTRA_RECORDS_KEY: [stored]}
    rn = _fake_run({"steps": [step_record]})
    live = engine_step._LiveExtras(rn, step_record)
    running = ExtraRecord(name="review · fix 1", type="agent", status="running", duration_s=0.0, kind=RecordKind.FIX)
    done = ExtraRecord(
        name="review · fix 1", type="agent", status="pass", duration_s=1.0, summary="ok", kind=RecordKind.FIX
    )

    live.publish([running])
    assert [(e["name"], e["status"]) for e in step_record[EXTRA_RECORDS_KEY]] == [
        ("stored", "pass"),
        ("review · fix 1", "running"),
    ]
    assert [kind for kind, _ in rn.log.events] == ["step_start"]
    assert persisted == [step_record]

    live.publish([done])
    assert [(e["name"], e["status"]) for e in step_record[EXTRA_RECORDS_KEY]] == [
        ("stored", "pass"),
        ("review · fix 1", "pass"),
    ]
    assert [kind for kind, _ in rn.log.events] == ["step_start", "step_done"]

    # The engine logs returned extras through the publisher: already published transitions are not repeated.
    live.log(done)
    assert [kind for kind, _ in rn.log.events] == ["step_start", "step_done"]

    # Extras that were never published live get both transition events here.
    other = ExtraRecord(name="review · check 1", type="shell", status="pass", duration_s=0.5, kind=RecordKind.CHECK)
    live.log(other)
    assert [kind for kind, _ in rn.log.events] == ["step_start", "step_done", "step_start", "step_done"]


def test_a_reused_gate_approval_logs_the_records_of_the_first_dispatch_once(monkeypatch):
    """The step runs again with a publisher of its own: the first dispatch's records are not logged again."""
    fix = ExtraRecord(name="review · fix 1", type="agent", status="pass", duration_s=1.0, kind=RecordKind.FIX)
    second = ExtraRecord(name="review · fix 2", type="agent", status="pass", duration_s=1.0, kind=RecordKind.FIX)
    step_record: dict[str, Any] = {"name": "review", "type": "pr_review", "status": "running"}
    rn = _fake_run({"steps": [step_record]})
    rn.ctx, rn.spec, rn.trigger, rn.agent_sessions = {}, {}, "manual", []
    monkeypatch.setattr(engine_step, "_persist_steps", lambda _rn: None)
    monkeypatch.setattr(engine, "_approval_context", lambda *_a, **_k: SimpleNamespace(merged=lambda _o: "approval"))
    monkeypatch.setattr(engine, "_resolve_gate_head", lambda _rn, approval: approval)
    monkeypatch.setattr(engine, "_reused_gate_approval", lambda *_a, **_k: "reused")
    monkeypatch.setattr(engine, "_apply_reused_approval", lambda *_a: None)
    results = [([fix], {"ok": True, "needs_approval": True}), ([second], {"ok": True})]

    def dispatch(ctx, _step, _emit):
        extras, res = results.pop(0)
        ctx[LIVE_EXTRAS_CTX].publish(extras)
        return {**res, EXTRA_RECORDS_KEY: [e.to_dict() for e in extras]}

    monkeypatch.setattr(engine, "_dispatch_step", dispatch)
    res, extras = engine_step._dispatch_and_collect(rn, {}, step_record)
    waiting, res, extras, _dur = engine_step._maybe_wait_for_approval(
        rn, {}, step_record, "review", res, extras, 1, None, 0.0, 0.0
    )
    engine_step._log_extra_records(rn, extras)
    assert waiting is None and res["ok"] is True
    done = [fields["step_name"] for kind, fields in rn.log.events if kind == "step_done"]
    assert done == ["review · fix 1", "review · fix 2"]
    assert [e["name"] for e in step_record[EXTRA_RECORDS_KEY]] == ["review · fix 1", "review · fix 2"]


def test_log_extra_records_routes_through_live_publisher_when_present(monkeypatch):
    live = SimpleNamespace(logged=[], log=lambda extra: live.logged.append(extra))
    logged = []
    monkeypatch.setattr(engine, "_log_extra_record", lambda _rn, extra: logged.append(extra))
    extra = ExtraRecord(name="review · fix 1", type="agent", status="pass", duration_s=1.0, kind=RecordKind.FIX)
    rn: Any = SimpleNamespace(ctx={LIVE_EXTRAS_CTX: live})
    engine_step._log_extra_records(rn, [extra])
    assert live.logged == [extra] and logged == []
    rn.ctx = {}
    engine_step._log_extra_records(rn, [extra])
    assert logged == [extra]


def test_apply_extra_records_upserts_live_published_slot_and_appends_new_ones():
    step_record = {
        EXTRA_RECORDS_KEY: [
            {"name": "stored", "type": "agent", "status": "pass"},
            {"name": "review · fix 1", "type": "agent", "status": "running", "kind": "fix"},
        ]
    }
    res = {
        EXTRA_RECORDS_KEY: [
            {"name": "review · fix 1", "type": "agent", "status": "pass", "kind": "fix"},
            {"name": "review · check 1", "type": "shell", "status": "pass", "kind": "check"},
        ]
    }
    extras = engine_step._apply_extra_records(step_record, res)
    assert EXTRA_RECORDS_KEY not in res
    assert [(e.name, e.status) for e in extras] == [("review · fix 1", "pass"), ("review · check 1", "pass")]
    assert [(e["name"], e["status"]) for e in step_record[EXTRA_RECORDS_KEY]] == [
        ("stored", "pass"),
        ("review · fix 1", "pass"),
        ("review · check 1", "pass"),
    ]


def test_apply_extra_records_never_replaces_records_stored_before_this_invocation():
    """A fresh loop after resume may reuse names: stored pre-pause records stay, the new copy is stored once."""
    old = {
        "name": "review · round 2",
        "type": "agent",
        "status": "pass",
        "summary": "old",
        "usage": {"total_tokens": 1},
    }
    new_running = {"name": "review · round 2", "type": "agent", "status": "running", "summary": "new"}
    step_record = {EXTRA_RECORDS_KEY: [old, new_running]}
    res = {
        EXTRA_RECORDS_KEY: [
            {
                "name": "review · round 2",
                "type": "agent",
                "status": "pass",
                "summary": "new",
                "usage": {"total_tokens": 2},
            }
        ]
    }
    extras = engine_step._apply_extra_records(step_record, res, existing=1)
    assert [(e.name, e.status) for e in extras] == [("review · round 2", "pass")]
    records = step_record[EXTRA_RECORDS_KEY]
    assert len(records) == 2
    assert records[0] == old
    assert records[1]["summary"] == "new" and records[1]["status"] == "pass"
    assert records[1]["usage"] == {"total_tokens": 2}


def test_upsert_extra_skips_stored_records_when_no_live_copy_exists():
    step_record = {
        EXTRA_RECORDS_KEY: [
            {"name": "review · fix 1", "type": "agent", "status": "pass", "summary": "old"},
            {"name": "review · check 1", "type": "shell", "status": "pass"},
        ]
    }
    extra = ExtraRecord(name="review · fix 1", type="agent", status="pass", duration_s=1.0, summary="new")
    engine_step._upsert_extra(step_record, extra, existing=2)
    assert [(r["name"], r.get("summary")) for r in step_record[EXTRA_RECORDS_KEY]] == [
        ("review · fix 1", "old"),
        ("review · check 1", None),
        ("review · fix 1", "new"),
    ]


def test_a_dropped_running_extra_gets_an_end_in_both_logs(monkeypatch):
    """Its start is logged already: without an end the step bar and the trace keep it running."""
    monkeypatch.setattr(engine_step, "_persist_steps", lambda _rn: None)
    step_record: dict[str, Any] = {"name": "review"}
    rn = _fake_run({"steps": [step_record]})
    lines: list[str] = []
    rn.emit = lambda message, *_level: lines.append(message)
    live = engine_step._LiveExtras(rn, step_record)
    first = ExtraRecord(name="review · round 2", type="pr_review", status="running", duration_s=0.0)

    live.publish([first])
    live.publish([])
    live.publish([])
    assert lines == ["▶ review · round 2 [pr_review]", engine_step._t("engine.extra_aborted", name=first.name)]
    assert [(kind, data.get("status")) for kind, data in rn.log.events] == [
        ("step_start", None),
        ("step_done", "error"),
    ]

    live.publish([first])  # the same round again: a new start
    assert lines[2:] == ["▶ review · round 2 [pr_review]"]


def test_dropping_an_aborted_gate_fix_round_logs_its_end_and_keeps_stored_records(monkeypatch):
    monkeypatch.setattr(engine_step, "_persist_steps", lambda _rn: None)
    stored = {"name": "gate · fix 1", "type": "agent", "status": "running"}  # before this invocation
    step_record = {"name": "gate", EXTRA_RECORDS_KEY: [stored, dict(stored)]}
    rn = _fake_run({"steps": [step_record]})
    rn.emit = lambda *_args: None
    engine_step._drop_running_fix_extras(rn, step_record, 1)
    assert step_record[EXTRA_RECORDS_KEY] == [stored]
    assert [(kind, data["step_name"]) for kind, data in rn.log.events] == [("step_done", "gate · fix 1")]
