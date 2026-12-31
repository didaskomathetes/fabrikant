"""SQL run store (ADR 0034, #277): schema/migration, SQLite pragmas, DB constraints (one test each),
strict record mapping, session log in the store, backend selection.

The backend-neutral store suite (operations, preconditions, round-trip) is in test_runstore.py."""

import json
import logging
import re
from dataclasses import replace

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from helpers import approve_gate
from pg_support import sqlite_only
from sqlalchemy import insert, inspect, text
from sqlalchemy.exc import IntegrityError

from fabrikant import config, kpis, observability, runs, sessionlog
from fabrikant.runschema import (
    approval_permissions,
    approvals,
    metadata,
    review_findings,
    review_results,
    run_artifacts,
    run_checkpoints,
    run_events,
    run_vars,
    steps,
    verify_checks,
)
from fabrikant.runschema import (
    run_leases as run_leases_table,
)
from fabrikant.runschema import runs as runs_table
from fabrikant.runstore import STORE, LoopStateChange, PreconditionError, RunStoreError, sql_store
from fabrikant.runstore_sql import InvalidRecordError, SqlRunStore, alembic_config, make_engine, migrate, store_for_url
from fabrikant.steprecords import step_rounds


@pytest.fixture
def sql(runs_dir) -> SqlRunStore:
    return sql_store()


def _rec(**kw):
    return {"id": "r1", "loop": "l", "status": "running", "started": "2026-01-01T00:00:00+00:00", **kw}


# ---------------------------------------------------------------- Backend selection, engine, migration
@sqlite_only
def test_db_url_lives_in_state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    assert config.db_url() == f"sqlite:///{tmp_path / 'state' / config.DB_FILENAME}"
    monkeypatch.setenv(config.DB_URL_ENV, "sqlite:///x.db")
    assert config.db_url() == "sqlite:///x.db"


@sqlite_only
def test_sql_backend_uses_default_sqlite_file_in_state_dir(sql):
    assert sql.engine.url.database == str(config.STATE_DIR / config.DB_FILENAME)
    assert (config.STATE_DIR / config.DB_FILENAME).is_file()
    assert STORE.backend() is sql  # created once per URL
    assert sql_store() is sql
    assert sql.backend() is sql


@sqlite_only
def test_sqlite_pragmas(sql):
    with sql.engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == config.SQLITE_BUSY_TIMEOUT_MS
        # lower() is Unicode-capable (Python), not just ASCII like SQLite's builtin
        assert conn.exec_driver_sql("SELECT lower('ÄÖÜ')").scalar() == "äöü"


def test_upgrade_head_on_empty_db_matches_schema(tmp_path):
    """Alembic `upgrade head` on an empty DB produces exactly the schema from fabrikant.runschema."""
    engine = make_engine(f"sqlite:///{tmp_path / 'm.db'}")
    migrate(engine)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), metadata)
        tables = set(inspect(conn).get_table_names())
        version = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
    engine.dispose()
    assert diff == []
    assert tables == set(metadata.tables) | {"alembic_version"}
    assert version == "0036"


@sqlite_only
def test_branch_overrides_migration_downgrade_and_reupgrade(tmp_path):
    """0019 creates ``branch_overrides``; downgrading to 0018 drops it, upgrading recreates it."""
    engine = make_engine(f"sqlite:///{tmp_path / 'm.db'}")
    migrate(engine)
    with engine.connect() as conn:
        assert "branch_overrides" in inspect(conn).get_table_names()
    cfg = alembic_config()
    with engine.connect() as conn, conn.begin():
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0018")
    with engine.connect() as conn:
        assert "branch_overrides" not in inspect(conn).get_table_names()
    migrate(engine)
    with engine.connect() as conn:
        assert "branch_overrides" in inspect(conn).get_table_names()
    engine.dispose()


def test_loop_state_changes_import_is_idempotent(sql):
    """Legacy audit import: re-importing the same records (second instance / failed rename) adds no
    duplicates, keyed on ts/actor/project/loop/from/to/until; identical records within one import
    keep their multiplicity."""
    rec = LoopStateChange(
        ts="2026-01-01T00:00:00+00:00", actor="alice", project="p", loop="l", from_state="active", to_state="paused"
    )
    sql.loop_state_changes_import([rec, rec])
    assert len(sql.loop_state_changes()) == 2  # both copies of the batch kept
    sql.loop_state_changes_import([rec, rec])  # second instance imports the same file again
    assert len(sql.loop_state_changes()) == 2  # no duplicates
    sql.loop_state_changes_import([replace(rec, actor="bob")])  # a different record still lands
    assert [r.actor for r in sql.loop_state_changes()] == ["alice", "alice", "bob"]


def test_migrate_is_idempotent(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'm.db'}")
    migrate(engine)
    migrate(engine)
    engine.dispose()


def test_unusable_db_url_raises_store_error(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises((RunStoreError, OSError)):
        store_for_url(f"sqlite:///{blocker / 'sub' / 'db.sqlite'}")


# ---------------------------------------------------------------- DB constraints (one test per constraint)
def _seed_run(conn, run_id="r1", status="running"):
    conn.execute(insert(runs_table).values(id=run_id, project="p", loop="l", status=status))


def _seed_step(conn, status="pass"):
    _seed_run(conn)
    conn.execute(insert(steps).values(run_id="r1", idx=0, name="a", type="shell", status=status))


CONSTRAINT_CASES = {
    "run_status": lambda c: c.execute(insert(runs_table).values(id="r", project="p", loop="l", status="weird")),
    "run_id_empty": lambda c: c.execute(insert(runs_table).values(id="", project="p", loop="l", status="pass")),
    "run_project_empty": lambda c: c.execute(insert(runs_table).values(id="r", project="", loop="l", status="pass")),
    "run_loop_required": lambda c: c.execute(insert(runs_table).values(id="r", project="p", status="pass")),
    "run_status_required": lambda c: c.execute(insert(runs_table).values(id="r", project="p", loop="l")),
    "run_failure_kind_value": lambda c: c.execute(
        insert(runs_table).values(id="r", project="p", loop="l", status="fail", failure_kind="bogus")
    ),
    "run_failure_kind_only_failed": lambda c: c.execute(
        insert(runs_table).values(id="r", project="p", loop="l", status="pass", failure_kind="outcome")
    ),
    "run_attempt_non_negative": lambda c: c.execute(
        insert(runs_table).values(id="r", project="p", loop="l", status="pass", attempt=-1)
    ),
    "run_id_unique": lambda c: (_seed_run(c), _seed_run(c)),
    "step_fk_run": lambda c: c.execute(insert(steps).values(run_id="nope", idx=0, name="a", type="t", status="pass")),
    "step_status": lambda c: _seed_step(c, status="weird"),
    "step_name_required": lambda c: (
        _seed_run(c),
        c.execute(insert(steps).values(run_id="r1", idx=0, type="t", status="pass")),
    ),
    "step_idx_non_negative": lambda c: (
        _seed_run(c),
        c.execute(insert(steps).values(run_id="r1", idx=-1, name="a", type="t", status="pass")),
    ),
    "step_failure_kind_only_failed": lambda c: (
        _seed_run(c),
        c.execute(insert(steps).values(run_id="r1", idx=0, name="a", type="t", status="pass", failure_kind="unknown")),
    ),
    "review_fk_step": lambda c: (
        _seed_run(c),
        c.execute(insert(review_results).values(run_id="r1", step_idx=5, verdict="approved")),
    ),
    "review_verdict_required": lambda c: (
        _seed_step(c),
        c.execute(insert(review_results).values(run_id="r1", step_idx=0)),
    ),
    "review_round_positive": lambda c: (
        _seed_step(c),
        c.execute(insert(review_results).values(run_id="r1", step_idx=0, verdict="approved", round=0)),
    ),
    "finding_fk_review": lambda c: (
        _seed_step(c),
        c.execute(insert(review_findings).values(run_id="r1", step_idx=0, seq=0, text="x")),
    ),
    "verify_name_required": lambda c: (
        _seed_step(c),
        c.execute(insert(verify_checks).values(run_id="r1", step_idx=0, seq=0, ok=True)),
    ),
    "approval_status": lambda c: (_seed_run(c), c.execute(insert(approvals).values(run_id="r1", status="maybe"))),
    "approval_reason": lambda c: (
        _seed_run(c),
        c.execute(insert(approvals).values(run_id="r1", status="pending", reason="bogus")),
    ),
    "approval_fk_run": lambda c: c.execute(insert(approvals).values(run_id="nope", status="pending")),
    "permission_fk_approval": lambda c: (
        _seed_run(c),
        c.execute(insert(approval_permissions).values(run_id="r1", seq=0, permission="x")),
    ),
    "var_scope": lambda c: (
        _seed_run(c),
        c.execute(insert(run_vars).values(run_id="r1", scope="x", name="a", type="str", value="v")),
    ),
    "var_type": lambda c: (
        _seed_run(c),
        c.execute(insert(run_vars).values(run_id="r1", scope="vars", name="a", type="list", value="v")),
    ),
    "var_fk_run": lambda c: c.execute(
        insert(run_vars).values(run_id="nope", scope="vars", name="a", type="str", value="")
    ),
    "event_fk_run": lambda c: c.execute(insert(run_events).values(run_id="nope", seq=1, ts="t", kind="k")),
    "event_kind_not_empty": lambda c: (
        _seed_run(c),
        c.execute(insert(run_events).values(run_id="r1", seq=1, ts="t", kind="")),
    ),
    "artifact_fk_run": lambda c: c.execute(
        insert(run_artifacts).values(run_id="nope", kind="report", path="p", created_at="t")
    ),
    "checkpoint_fk_run": lambda c: c.execute(
        insert(run_checkpoints).values(run_id="nope", step_idx=0, step_name="a", status="pass")
    ),
    "checkpoint_once_per_step": lambda c: (
        _seed_run(c),
        c.execute(insert(run_checkpoints).values(run_id="r1", step_idx=0, step_name="a", status="pass")),
        c.execute(insert(run_checkpoints).values(run_id="r1", step_idx=0, step_name="a", status="pass")),
    ),
}


@pytest.mark.parametrize("case", sorted(CONSTRAINT_CASES))
def test_db_rejects_invalid_state(sql, case):
    with pytest.raises(IntegrityError), sql.engine.begin() as conn:
        CONSTRAINT_CASES[case](conn)
    with sql.engine.connect() as conn:  # transaction rolled back
        assert conn.execute(text("SELECT count(*) FROM runs")).scalar() == 0


def test_deleting_a_run_cascades_to_children(sql):
    sql.create("p", "r1", _rec(steps=[{"name": "a", "type": "shell", "status": "pass", "usage": {"model": "m"}}]))
    with sql.engine.begin() as conn:
        conn.execute(runs_table.delete())
        assert conn.execute(text("SELECT count(*) FROM steps")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM step_usage")).scalar() == 0


# ---------------------------------------------------------------- Strict record mapping
@pytest.mark.parametrize(
    ("record", "reason"),
    [
        (_rec(surprise=1), "unknown fields surprise"),
        (_rec(note=5), "run.note: text erwartet"),
        (_rec(resumed="yes"), "run.resumed: bool erwartet"),
        (_rec(attempt=True), "run.attempt: int erwartet"),
        (_rec(vars={"a": [1]}), "vars.a: skalarer Wert"),
        (_rec(id="other"), "record id"),
        (_rec(steps=["broken"]), r"steps\[0\]: Objekt erwartet"),
        (_rec(steps=[{"name": "a", "type": "t", "status": "pass", "extra": 1}]), "unknown fields extra"),
        (_rec(steps=[{"name": "a", "type": "t", "status": "pass", "usage": {"tokens": 1}}]), "usage: unknown fields"),
        (_rec(steps=[{"name": "a", "type": "t", "status": "pass", "review": {"verdict": "x", "pr": "abc"}}]), "pr"),
        (_rec(approval={"reason": "step", "permissions": [1]}), "permissions"),
        (_rec(status="weird"), "(?i)status|check"),
        (_rec(steps=[{"name": "a", "status": "pass"}]), "(?i)not.null"),  # type missing
        (_rec(status="pass", failure_kind="outcome"), "(?i)check"),  # failure_kind only on fail/error
    ],
)
def test_invalid_records_are_rejected_and_nothing_is_written(sql, record, reason):
    with pytest.raises(InvalidRecordError, match=reason):
        sql.create("p", "r1", record)
    assert sql.get_record("r1") is None


def test_invalid_update_leaves_stored_record_unchanged(sql):
    sql.create("p", "r1", _rec(note="keep"))
    with pytest.raises(InvalidRecordError):
        sql.write("p", "r1", _rec(note="new", bogus=True))
    assert sql.get_record("r1")["note"] == "keep"


def test_run_id_belongs_to_one_project(sql):
    sql.create("p", "r1", _rec())
    with pytest.raises(PreconditionError, match="gehört zu Projekt 'p'"):
        sql.write("q", "r1", _rec(), allow_missing=True)


def test_steps_output_and_foreign_finding_fields_are_dropped(sql):
    review = {"verdict": "approved", "pr": "7", "findings": [{"severity": "low", "text": "t", "file": "x.py"}, "raw"]}
    sql.create(
        "p", "r1", _rec(steps_output={"a": "b"}, steps=[{"name": "r", "type": "r", "status": "pass", "review": review}])
    )
    stored = sql.get_record("r1")
    assert "steps_output" not in stored
    assert stored["steps"][0]["review"] == {
        "verdict": "approved",
        "pr": 7,
        "findings": [{"severity": "low", "text": "t"}, {"text": "raw"}],
    }


def test_approval_status_is_stored_as_real_state(sql):
    sql.create("p", "r1", _rec(status="needs_approval", waiting_step="tier-approval", approval={"reason": "tier"}))
    sql.mark_approval_queued("p", "r1", sql.get_record("r1"), actor="ann")
    sql.reject("p", "r1", sql.get_record("r1"), actor="bob")
    with sql.engine.connect() as conn:
        rows = conn.execute(text("SELECT status, reason FROM approvals")).all()
    assert rows == [("rejected", "tier")]


def test_queued_approval_state(sql):
    sql.create("p", "r1", _rec(status="needs_approval", approval={"reason": "step"}))
    sql.mark_approval_queued("p", "r1", sql.get_record("r1"), actor="ann")
    with sql.engine.connect() as conn:
        assert conn.execute(text("SELECT status FROM approvals")).scalar() == "queued"
    assert sql.get("r1").approval.status.value == "queued"  # type: ignore[union-attr]


# ---------------------------------------------------------------- Read paths outside the store (runs, scheduler)
def test_runs_readers_work_on_sql_backend(sql):
    sql.create("p", "a", _rec(id="a", status="needs_approval", trigger="on_issue:#1", vars={"issue_number": "1"}))
    sql.create("p", "b", _rec(id="b", status="pass", started="2026-01-02T00:00:00+00:00"))
    assert runs.get_run("a", "p")["status"] == "needs_approval"
    assert runs.get_run("a", "nope")["id"] == "a"  # fallback across all projects
    assert [r["id"] for r in runs.list_runs("p")] == ["b", "a"]
    assert [r["id"] for r in runs.pending_approvals()] == ["a"]
    assert runs.loop_run_triggers("p", "l") == {"on_issue:#1", ""}
    assert runs.paused_dedupe_keys("p", "l") == {"issue_number=1"}
    assert runs.find_run("b").status.value == "pass"  # type: ignore[union-attr]


def test_reap_orphaned_runs_on_sql_backend(sql, monkeypatch):
    from fabrikant import retry_chains

    monkeypatch.setattr(retry_chains, "record_run_end", lambda *a, **k: None)
    monkeypatch.setattr(retry_chains, "release_stale_claims", lambda: None)
    monkeypatch.setattr("fabrikant.specs.load_projects", lambda: {})
    sql.create("p", "a", _rec(id="a"))
    sql.create("p", "b", _rec(id="b", status="pass"))
    assert runs.reap_orphaned_runs() == ["a"]
    assert sql.get_record("a")["status"] == "error"


def test_stale_check_on_sql_backend(sql, monkeypatch):
    from fabrikant import scheduler

    monkeypatch.setattr(scheduler.retry_chains, "on_run_finished_safe", lambda *a, **k: {})
    monkeypatch.setattr(scheduler, "_notify", lambda *a, **k: [])
    monkeypatch.setattr(scheduler, "load_projects", lambda: {})
    sql.create("p", "old", _rec(id="old", started="2020-01-01T00:00:00+00:00"))
    sql.create("p", "new", _rec(id="new", started=config.utcnow().isoformat()))
    # ADR 0099: a young run is reaped only when its liveness lease expired — "new" is held by a live owner.
    sql.run_lease_claim("p", "new", "other-host:1:x", config.utcnow().timestamp())
    scheduler.Scheduler.__new__(scheduler.Scheduler)._check_stale_runs()
    assert sql.get_record("old")["status"] == "error" and sql.get_record("new")["status"] == "running"


# ---------------------------------------------------------------- Session log in the store (ADR 0002)
def test_session_log_lives_in_the_store(sql, tmp_path, monkeypatch):
    # Hermetic: point FABRIKANT_HOME at tmp_path so a leftover legacy sessionlog.db
    # in the real home (e.g. a scaffolded checkout) cannot affect the final assert.
    monkeypatch.setattr(config, "FABRIKANT_HOME", tmp_path)
    sql.create("p", "r1", _rec())
    log = sessionlog.SessionLog("r1", "p", "l", "manual")
    log.start()
    log.event(
        "step_done",
        step_name="a",
        step_type="llm",
        status="pass",
        usage={"prompt_tokens": 3, "completion_tokens": 4, "cost_usd": 0.5},
    )
    log.event("tool_call", step_name="a", tool={"name": "bash"})
    log.event("message", step_name="a", text="hello")
    log.artifact("a", "report", "/tmp/x")
    log.checkpoint(0, "a", "pass")
    log.checkpoint(0, "a", "pass")  # Duplicate: append-only, silently swallowed (best-effort)
    log.finish("pass")
    step_usages = [
        json.loads(e["data"]).get("usage") or {}
        for e in sessionlog.session_log_dump("r1")["events"]
        if e["kind"] == "step_done"
    ]
    assert sum(u.get("prompt_tokens", 0) for u in step_usages) == 3
    assert sum(u.get("completion_tokens", 0) for u in step_usages) == 4
    assert sum(u.get("cost_usd", 0.0) for u in step_usages) == 0.5
    entries = sessionlog.transcript("r1")
    assert [(e.role, e.text or e.tool) for e in entries] == [("tool", {"name": "bash"}), ("assistant", "hello")]
    assert sessionlog.transcript("r1", after=entries[0].id)[0].text == "hello"
    with sql.engine.connect() as conn:
        kinds = [k for (k,) in conn.execute(text("SELECT kind FROM run_events ORDER BY seq"))]
        assert conn.execute(text("SELECT count(*) FROM run_checkpoints")).scalar() == 1
        assert conn.execute(text("SELECT count(*) FROM run_artifacts")).scalar() == 1
    assert kinds == ["run_start", "step_done", "tool_call", "message", "run_end"]
    assert not sessionlog.db_path().exists()  # no separate sessionlog.db


def test_session_log_resume_continues_sequence(sql):
    sql.create("p", "r1", _rec())
    sessionlog.SessionLog("r1", "p", "l").start()
    resumed = sessionlog.SessionLog("r1", "p", "l")
    resumed.start()
    with sql.engine.connect() as conn:
        assert [s for (s,) in conn.execute(text("SELECT seq FROM run_events ORDER BY id"))] == [1, 2]


def test_session_log_redacts_and_never_raises(sql, monkeypatch):
    monkeypatch.setattr(observability, "_redact", lambda s: s.replace("secret", "***"))  # the one emit redaction
    sql.create("p", "r1", _rec())
    log = sessionlog.SessionLog("r1", "p", "l")
    log.event("message", text="secret")
    sessionlog.SessionLog("unknown-run", "p", "l").event("message", text="x")  # FK violated -> warn and discard
    with sql.engine.connect() as conn:
        assert json.loads(conn.execute(text("SELECT data FROM run_events")).scalar())["text"] == "***"


def test_session_log_sql_write_failure_warns_and_drops(sql, monkeypatch, caplog):
    """A failed SQL write is diagnosable (error kind only) and the entry is dropped — no local fallback (#62)."""
    sql.create("p", "r1", _rec())

    def boom(*args, **kwargs):
        raise RunStoreError("run_events insert failed")

    monkeypatch.setattr(sql.session_log, "event", boom)
    log = sessionlog.SessionLog("r1", "p", "l")
    with caplog.at_level(logging.WARNING, logger="fabrikant.sessionlog"):
        log.event("message", text="kept")

    assert "RunStoreError" in caplog.text
    with sql.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM run_events")).scalar() == 0


def test_session_log_warns_once_per_run_and_never_logs_event_content(sql, caplog):
    """A real constraint violation: SQLAlchemy's message quotes the parameters, i.e. the event text."""
    log = sessionlog.SessionLog("unknown-run", "p", "l")
    with caplog.at_level(logging.WARNING, logger="fabrikant.sessionlog"):
        for _ in range(3):
            log.event("message", text="private reply")

    assert len(caplog.records) == 1
    # The driver's class differs per database: sqlite3.IntegrityError, psycopg.errors.ForeignKeyViolation.
    assert re.search(r"InvalidRecordError, (IntegrityError|ForeignKeyViolation)", caplog.text)
    assert "private reply" not in caplog.text
    assert caplog.records[0].exc_info is None


def test_session_log_failed_writes_are_dropped_not_partly_stored(sql, monkeypatch):
    """Failed writes never reach the readers: the dump shows only what the store holds (#62)."""
    sql.create("p", "r1", _rec())
    log = sessionlog.SessionLog("r1", "p", "l")
    log.event("message", text="stored")

    def boom(*args, **kwargs):
        raise RunStoreError("insert failed")

    with monkeypatch.context() as broken:
        for method in ("event", "checkpoint", "artifact"):
            broken.setattr(sql.session_log, method, boom)
        log.event("message", text="rejected")
        log.checkpoint(0, "build", "pass")
        log.artifact("build", "log", "out.txt")

    dump = sessionlog.session_log_dump("r1")
    assert [e["seq"] for e in dump["events"]] == [1]  # no step_done event: nothing to aggregate
    assert dump["checkpoints"] == [] and dump["artifacts"] == []


def test_session_log_store_lookup_failure_warns_and_drops(monkeypatch, caplog):
    """Even resolving the SQL log fails best-effort: warn and drop the entry (#62, no local fallback)."""

    def boom():
        raise RunStoreError("store unavailable")

    monkeypatch.setattr(sessionlog, "_sql_log", boom)
    log = sessionlog.SessionLog("offline", "p", "l")
    with caplog.at_level(logging.WARNING, logger="fabrikant.sessionlog"):
        log.event("message", text="kept")

    assert "RunStoreError" in caplog.text


# ---------------------------------------------------------------- Engine end-to-end on the SQL store
def _spec(projects_dir, name: str, steps_yaml: str) -> str:
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: /tmp\nloops:\n  t:\n    steps:\n{steps_yaml}"
    )
    return name


def test_engine_pause_approve_resume_on_sql_store(sql, projects_dir):
    """run_loop → needs_approval → Approve → Resume: all through the SQL store, no run JSON."""
    from fabrikant import engine

    name = _spec(
        projects_dir,
        "sqlflow",
        "      - {name: ok, type: shell, cmd: 'echo hi'}\n"
        "      - {name: gated, type: shell, cmd: 'echo {issue_number}', approval: true}\n",
    )
    rec = engine.run_loop(name, "t", trigger="on_issue:#42", initial_vars={"issue_number": "42"})
    assert rec["status"] == "needs_approval"
    stored = sql.get_record(rec["id"], name)
    assert stored["vars"]["issue_number"] == "42" and stored["approval"]["step"] == "gated"
    assert sql.get(rec["id"]).approval.status.value == "pending"  # type: ignore[union-attr]

    approve_gate(name, rec["id"], "ann")  # its step_run request (ADR 0078 stage 2)
    done = engine.run_loop(name, "t", resume_id=rec["id"])
    assert done["status"] == "pass"
    final = sql.get_record(rec["id"], name)
    assert final["status"] == "pass" and final["resumed"] is True and final["approved_by"] == "ann"
    assert [(s["name"], s["status"]) for s in final["steps"]] == [("ok", "pass"), ("gated", "pass")]
    assert sql.get(rec["id"]).approval.status.value == "approved"  # type: ignore[union-attr]
    assert not list(config.RUNS_DIR.glob("*/*.json"))  # no run JSON
    with sql.engine.connect() as conn:
        kinds = [k for (k,) in conn.execute(text("SELECT kind FROM run_events WHERE run_id = :r"), {"r": rec["id"]})]
    assert kinds.count("run_start") == 2 and kinds[-1] == "run_end"


def test_engine_failed_run_is_searchable_on_sql_store(sql, projects_dir):
    from fabrikant import engine, runsearch

    name = _spec(projects_dir, "sqlfail", "      - {name: s1, type: shell, cmd: 'exit 127'}\n")
    rec = engine.run_loop(name, "t")
    assert rec["status"] == "fail"
    assert sql.get_record(rec["id"])["failure_kind"] == "environment"
    hits = runsearch.search_runs(name, status="fail", failure_kind="environment")["runs"]
    assert [h["id"] for h in hits] == [rec["id"]]


# ---------------------------------------------------------------- No run JSON outside the store (ADR 0034, #276/#277)
RUN_JSON_PATTERNS = (r'glob\("\*\.json"\)', r'glob\("\*/\*\.json"\)', r"\{run_id\}\.json")


def test_no_module_outside_the_store_reads_run_json():
    """runs/migrate.py is the one read-only exception: the JSON importer scans runs/ (#62)."""
    import re
    from pathlib import Path

    src = Path(config.__file__).resolve().parent
    offenders = [
        f"{path.relative_to(src)}: {pattern}"
        for path in src.rglob("*.py")
        if path.relative_to(src).as_posix() not in ("runs/store.py", "runs/migrate.py")
        for pattern in RUN_JSON_PATTERNS
        if re.search(pattern, path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_migration_0029_adds_an_empty_auth_mode_to_existing_connections(tmp_path):
    """0028 → 0029 adds connections.auth_mode; existing rows stay empty (unset) and keep their secret."""
    engine = make_engine(f"sqlite:///{tmp_path / 'auth_mode.db'}")
    migrate(engine, "0028")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO connections"
                " (name, kind, driver, endpoint, model, models, username, secret, is_default, updated_at)"
                " VALUES ('legacy', 'agent', 'claude_code', '', 'sonnet', '[]', '', 'encrypted-secret', 0, '')"
            )
        )
    migrate(engine)
    with engine.connect() as conn:
        row = conn.execute(text("SELECT secret, auth_mode FROM connections WHERE name = 'legacy'")).one()
    assert (row.secret, row.auth_mode) == ("encrypted-secret", "")


def test_migration_0028_backfills_extra_record_kinds_for_round_counts(tmp_path):
    """0027 → 0028 backfills only English-named rows; the store counts rounds by kind for gate/pr_review."""
    engine = make_engine(f"sqlite:///{tmp_path / 'kind.db'}")
    migrate(engine, "0027")
    with engine.begin() as conn:
        _seed_run(conn, "r1")
        for idx, name, step_type in ((0, "gate", "shell"), (1, "review", "pr_review"), (2, "other", "shell")):
            conn.execute(
                text("INSERT INTO steps (run_id, idx, name, type, status) VALUES ('r1', :idx, :name, :type, 'pass')"),
                {"idx": idx, "name": name, "type": step_type},
            )
        extras = [
            (0, 0, "gate · fix 1", "agent", 1.5),
            (0, 1, "gate · retry 1", "shell", 0.5),
            (0, 2, "gate · Fix 1", "agent", 9.0),  # legacy German name: not backfilled
            (0, 3, "gate · fix 1 · retry 1", "shell", 0.25),  # last suffix decides
            (1, 0, "review · fix 1", "agent", 2.0),
            (1, 1, "review · round 2", "agent", 1.0),
            (1, 2, "review · check 1", "shell", 0.25),
            (2, 0, "custom repair", "agent", 3.0),  # unmatched name: stays NULL
        ]
        for step_idx, seq, name, record_type, duration in extras:
            conn.execute(
                text(
                    "INSERT INTO step_records (run_id, step_idx, seq, name, type, status, duration_s)"
                    " VALUES ('r1', :step_idx, :seq, :name, :type, 'pass', :duration)"
                ),
                {
                    "step_idx": step_idx,
                    "seq": seq,
                    "name": name,
                    "type": record_type,
                    "duration": duration,
                },
            )
    migrate(engine)
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT step_idx, seq, name, kind FROM step_records ORDER BY step_idx, seq")).all()
    assert [tuple(row) for row in rows] == [
        (0, 0, "gate · fix 1", "fix"),
        (0, 1, "gate · retry 1", "retry"),
        (0, 2, "gate · Fix 1", None),
        (0, 3, "gate · fix 1 · retry 1", "retry"),
        (1, 0, "review · fix 1", "fix"),
        (1, 1, "review · round 2", "review_round"),
        (1, 2, "review · check 1", "check"),
        (2, 0, "custom repair", None),
    ]
    store = SqlRunStore(engine)
    record = store.get_record("r1")
    assert record is not None
    assert [e["name"] for s in record["steps"] for e in s["extra_records"]] == [name for _, _, name, _, _ in extras]
    run = store.get("r1")
    assert run is not None
    gate, review, other = (step_rounds(step) for step in run.steps)
    assert gate == (1, [1.5])
    assert review == (1, [2.0])
    assert other == (0, [])
    assert kpis.loop_kpis([run]).rounds == 2
    engine.dispose()


def test_step_verdict_round_trips_and_migration_keeps_child_rows(sql, tmp_path):
    step = {"name": "audit-publish", "type": "shell", "status": "pass", "verdict": "fail"}
    sql.create("p", "v", _rec(id="v", status="pass", steps=[step]))
    stored = runs.get_run("v", "p")
    assert stored["steps"][0]["verdict"] == "fail"
    assert runs.find_run("v").verdict == "fail"  # type: ignore[union-attr]

    # 0002 → 0003 on a DB with a step + child row: ADD COLUMN must not cascade-delete anything.
    engine = make_engine(f"sqlite:///{tmp_path / 'up.db'}")
    migrate(engine, "0002")
    with engine.begin() as conn:
        _seed_step(conn)
        conn.execute(text("INSERT INTO step_usage (run_id, step_idx, model) VALUES ('r1', 0, 'm')"))
    migrate(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM step_usage").scalar() == 1
        assert conn.exec_driver_sql("SELECT verdict FROM steps").scalar() is None
    engine.dispose()


def test_step_extra_records_round_trip_and_migration(sql, tmp_path):
    """ADR 0097 (migration 0023): a step's extra visible records (fix session, re-run) round-trip in order."""
    extras = [
        {
            "name": "test · fix 1",
            "type": "agent",
            "status": "pass",
            "duration_s": 1.5,
            "summary": "s",
            "output": "o",
            "kind": "fix",
            "usage": {"model": "m", "total_tokens": 7},
        },
        {
            "name": "test · retry 1",
            "type": "shell",
            "status": "fail",
            "duration_s": 0.2,
            "summary": "",
            "output": "x",
            "failure_kind": "outcome",
            "kind": "retry",
        },
    ]
    step = {"name": "test", "type": "shell", "status": "fail", "failure_kind": "outcome", "extra_records": extras}
    sql.create("p", "fr", _rec(id="fr", status="fail", steps=[step]))
    stored = runs.get_run("fr", "p")
    assert stored["steps"][0]["extra_records"] == extras
    with pytest.raises(InvalidRecordError):
        sql.create(
            "p", "bad", _rec(id="bad", status="fail", steps=[{**step, "extra_records": [{**extras[0], "x": 1}]}])
        )
    with pytest.raises(InvalidRecordError):
        sql.create("p", "bad2", _rec(id="bad2", status="fail", steps=[{**step, "extra_records": [None]}]))

    # 0021 → 0022 → 0023 on a DB with a step + child row: the new table leaves existing rows alone; downgrade drops it.
    engine = make_engine(f"sqlite:///{tmp_path / 'up.db'}")
    migrate(engine, "0021")
    with engine.begin() as conn:
        _seed_step(conn)
        conn.execute(text("INSERT INTO step_usage (run_id, step_idx, model) VALUES ('r1', 0, 'm')"))
    migrate(engine)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM step_usage").scalar() == 1
        conn.execute(
            text(
                "INSERT INTO step_records (run_id, step_idx, seq, name, type, status) VALUES ('r1', 0, 0, 'n', 'shell', 'pass')"
            )
        )
    with engine.begin() as conn:
        cfg = alembic_config()
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0021")
    with engine.connect() as conn:
        assert "step_records" not in inspect(conn).get_table_names()
        assert conn.exec_driver_sql("SELECT count(*) FROM steps").scalar() == 1
    engine.dispose()


def test_escalation_approval_round_trips_and_migration_keeps_permissions(sql, tmp_path):
    """ADR 0059: reason=escalation + kind in the SQL store; 0003 → 0004 loses no approval permissions."""
    approval = {"reason": "escalation", "kind": "stalled", "why": "2 rounds without change"}
    sql.create("p", "e", _rec(id="e", status="needs_approval", approval=approval))
    assert runs.get_run("e", "p")["approval"] == approval

    engine = make_engine(f"sqlite:///{tmp_path / 'up4.db'}")
    migrate(engine, "0003")
    with engine.begin() as conn:
        _seed_step(conn)
        conn.execute(text("INSERT INTO approvals (run_id, status, reason) VALUES ('r1', 'pending', 'gate')"))
        conn.execute(text("INSERT INTO approval_permissions (run_id, seq, permission) VALUES ('r1', 0, 'push')"))
    migrate(engine)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM approval_permissions").scalar() == 1
        conn.execute(text("UPDATE approvals SET reason = 'escalation', kind = 'blocked' WHERE run_id = 'r1'"))
    engine.dispose()


def test_usage_cache_tokens_round_trip_and_migration_keeps_usage_rows(sql, tmp_path):
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 5,
        "cache_read_tokens": 80,
        "cache_write_tokens": 10,
        "billing": "subscription",
    }
    step = {"name": "a", "type": "agent", "status": "pass", "usage": usage}
    sql.create("p", "c", _rec(id="c", status="pass", steps=[step]))
    assert runs.get_run("c", "p")["steps"][0]["usage"] == usage

    # 0004 → 0005: old rows stay, the new columns are NULL (= not reported).
    engine = make_engine(f"sqlite:///{tmp_path / 'up.db'}")
    migrate(engine, "0004")
    with engine.begin() as conn:
        _seed_step(conn)
        conn.execute(text("INSERT INTO step_usage (run_id, step_idx, prompt_tokens) VALUES ('r1', 0, 7)"))
    migrate(engine)
    with engine.connect() as conn:
        row = conn.exec_driver_sql(
            "SELECT prompt_tokens, cache_read_tokens, cache_write_tokens, billing FROM step_usage"
        ).one()
        assert tuple(row) == (7, None, None, None)
    engine.dispose()


def test_migration_0032_to_0033_keeps_usage_rows_and_downgrades(tmp_path):
    """0033 adds the resource columns (#681): old rows stay with NULL (= unknown); the downgrade drops only them."""
    engine = make_engine(f"sqlite:///{tmp_path / 'res.db'}")
    migrate(engine, "0032")
    with engine.begin() as conn:
        _seed_step(conn)
        conn.execute(text("INSERT INTO step_usage (run_id, step_idx, prompt_tokens) VALUES ('r1', 0, 7)"))
    migrate(engine)
    with engine.connect() as conn:
        row = conn.exec_driver_sql("SELECT prompt_tokens, cpu_seconds, memory_peak_bytes FROM step_usage").one()
        assert tuple(row) == (7, None, None)
    cfg = alembic_config()
    with engine.connect() as conn, conn.begin():
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0032")
    with engine.connect() as conn:
        assert "cpu_seconds" not in {c["name"] for c in inspect(conn).get_columns("step_usage")}
        assert conn.exec_driver_sql("SELECT prompt_tokens FROM step_usage").scalar() == 7
    engine.dispose()


def test_migration_0033_to_0034_adds_sandbox_image_and_downgrades(tmp_path):
    """0034 adds the resolved sandbox image reference (#415): old rows keep NULL; downgrade drops only it."""
    engine = make_engine(f"sqlite:///{tmp_path / 'img.db'}")
    migrate(engine, "0033")
    with engine.begin() as conn:
        _seed_run(conn)
    migrate(engine)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT sandbox_image FROM runs WHERE id = 'r1'").scalar() is None
        conn.execute(text("UPDATE runs SET sandbox_image = 'node@sha256:aaa' WHERE id = 'r1'"))
    cfg = alembic_config()
    with engine.connect() as conn, conn.begin():
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0033")
    with engine.connect() as conn:
        assert "sandbox_image" not in {c["name"] for c in inspect(conn).get_columns("runs")}
        assert conn.exec_driver_sql("SELECT count(*) FROM runs").scalar() == 1
    engine.dispose()


def test_golden_mark_round_trips_and_migration_0006_to_0007_keeps_rows(sql, tmp_path):
    """ADR 0068: golden mark in the SQL store; 0006 → 0007 keeps rows (golden NULL) and downgrades."""
    from fabrikant import golden

    sql.create("p", "g", _rec(id="g", status="pass"))
    assert golden.mark_baseline("p", "g", "nightly") is True
    assert golden.golden_for_run("g") == ("p", "nightly")
    assert golden.unmark_baseline("p", "g", "nightly") is True
    assert golden.golden_for_run("g") is None

    engine = make_engine(f"sqlite:///{tmp_path / 'g.db'}")
    migrate(engine, "0006")
    with engine.begin() as conn:
        _seed_run(conn)
    migrate(engine)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT golden FROM runs WHERE id = 'r1'").scalar() is None
        conn.execute(text("UPDATE runs SET golden = 'x' WHERE id = 'r1'"))
    with engine.begin() as conn:  # downgrade through batch mode
        cfg = alembic_config()
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0006")
    with engine.connect() as conn:
        assert "golden" not in {c["name"] for c in inspect(conn).get_columns("runs")}
        assert conn.exec_driver_sql("SELECT count(*) FROM runs").scalar() == 1
    engine.dispose()


def test_waiting_request_round_trips_and_migration_0009_keeps_permissions(sql, tmp_path):
    """ADR proposal 0078: the approval references the request it waits on; 0008 → 0009 → 0008 keeps approvals and
    their permission rows (a table rebuild in the downgrade would cascade-delete them)."""
    approval = {"reason": "gate", "step": "push", "decision_request": "dr_" + "a" * 24}
    sql.create("p", "pg", _rec(id="pg", status="needs_approval", approval=approval))
    assert runs.get_run("pg", "p")["approval"] == approval

    engine = make_engine(f"sqlite:///{tmp_path / 'pg.db'}")
    migrate(engine, "0008")
    with engine.begin() as conn:
        _seed_step(conn)
        conn.execute(text("INSERT INTO approvals (run_id, status, reason) VALUES ('r1', 'pending', 'gate')"))
        conn.execute(text("INSERT INTO approval_permissions (run_id, seq, permission) VALUES ('r1', 0, 'push')"))
    migrate(engine)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT decision_request FROM approvals").scalar() is None
        assert conn.exec_driver_sql("SELECT count(*) FROM decision_requests").scalar() == 0
    with engine.begin() as conn:
        cfg = alembic_config()
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0008")
    with engine.connect() as conn:
        assert "decision_request" not in {c["name"] for c in inspect(conn).get_columns("approvals")}
        assert "decision_requests" not in inspect(conn).get_table_names()
        assert conn.exec_driver_sql("SELECT count(*) FROM approval_permissions").scalar() == 1
    engine.dispose()


def _seed_request(conn, request_id: str, run_id: str | None, status: str, branch: str, kind: str = "git_push"):
    conn.execute(
        text(
            "INSERT INTO decision_requests (id, kind, project, source, run_id, subject, status, requested_by,"
            " requested_at) VALUES (:id, :kind, 'p', 'agent', :run, :subject, :status, 'agent', '2026-12-06')"
        ),
        {"id": request_id, "kind": kind, "run": run_id, "subject": json.dumps({"branch": branch}), "status": status},
    )


def test_migration_0011_binds_runs_waiting_on_a_git_push_request(tmp_path):
    """L1: a run that waits across the upgrade on a git_push request (pending, or approved with an interrupted
    effect) is bound to the request's branch, so the request still applies; ambiguous or closed requests bind
    nothing."""
    engine = make_engine(f"sqlite:///{tmp_path / 'pb.db'}")
    migrate(engine, "0010")
    with engine.begin() as conn:
        for run_id in ("waits", "approved", "two", "closed", "other_kind", "none"):
            _seed_run(conn, run_id, status="needs_approval")
        _seed_request(conn, "dr1", "waits", "pending", "fab/7")
        _seed_request(conn, "dr2", "approved", "approved", "fab/8")
        _seed_request(conn, "dr3", "two", "pending", "fab/a")
        _seed_request(conn, "dr4", "two", "pending", "fab/b")
        _seed_request(conn, "dr5", "closed", "applied", "fab/9")
        _seed_request(conn, "dr6", "other_kind", "pending", "fab/10", kind="spec_change")
        _seed_request(conn, "dr7", None, "pending", "fab/11")
    migrate(engine)
    with engine.connect() as conn:
        bound = dict(conn.exec_driver_sql("SELECT id, push_branch FROM runs").all())
    assert bound == {
        "waits": "fab/7",
        "approved": "fab/8",
        "two": None,
        "closed": None,
        "other_kind": None,
        "none": None,
    }
    engine.dispose()


def test_migration_0012_adds_the_memory_tables_and_downgrades(tmp_path):
    """ADR 0079 stage 1: 0011 → 0012 adds the memory tables (runs untouched); the downgrade removes them again."""
    memory_tables = {"memories", "memory_scopes", "memory_tags", "run_memory_refs"}
    engine = make_engine(f"sqlite:///{tmp_path / 'mem.db'}")
    migrate(engine, "0011")
    with engine.begin() as conn:
        _seed_run(conn, "kept", status="pass")
    migrate(engine)
    with engine.connect() as conn:
        assert memory_tables <= set(inspect(conn).get_table_names())
        assert conn.exec_driver_sql("SELECT id FROM runs").scalars().all() == ["kept"]
    cfg = alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0011")
    with engine.connect() as conn:
        assert not memory_tables & set(inspect(conn).get_table_names())
        assert conn.exec_driver_sql("SELECT id FROM runs").scalars().all() == ["kept"]
    engine.dispose()


def test_migration_0014_adds_run_leases_and_downgrades(tmp_path):
    """ADR 0075 stage 2 (#51): 0013 → 0014 adds `run_leases`; the downgrade removes it again."""
    engine = make_engine(f"sqlite:///{tmp_path / 'leases.db'}")
    migrate(engine, "0013")
    with engine.begin() as conn:
        _seed_run(conn, "kept", status="running")
    migrate(engine)
    with engine.connect() as conn:
        assert "run_leases" in set(inspect(conn).get_table_names())
        conn.execute(insert(run_leases_table).values(run_id="kept", project="p", owner="o", heartbeat=1.0))
    cfg = alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0013")
    with engine.connect() as conn:
        assert "run_leases" not in set(inspect(conn).get_table_names())
        assert conn.exec_driver_sql("SELECT id FROM runs").scalars().all() == ["kept"]
    engine.dispose()


def test_migration_0015_adds_run_artifact_chunks_and_downgrades(tmp_path):
    """ADR 0082: 0014 → 0015 adds `run_artifact_chunks` and the run record's checkpoint columns; the downgrade removes
    them again and keeps the runs (no table rebuild, so nothing cascades)."""
    engine = make_engine(f"sqlite:///{tmp_path / 'artifacts.db'}")
    migrate(engine, "0014")
    with engine.begin() as conn:
        _seed_run(conn, "kept", status="fail")
    migrate(engine)
    with engine.connect() as conn:
        assert "run_artifact_chunks" in set(inspect(conn).get_table_names())
        assert {"checkpoint_store", "checkpoint_sha"} <= {c["name"] for c in inspect(conn).get_columns("runs")}
    cfg = alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0014")
    with engine.connect() as conn:
        assert "run_artifact_chunks" not in set(inspect(conn).get_table_names())
        assert "checkpoint_sha" not in {c["name"] for c in inspect(conn).get_columns("runs")}
        assert conn.exec_driver_sql("SELECT id FROM runs").scalars().all() == ["kept"]
    engine.dispose()


def test_migration_0025_adds_pause_artifact_fields_and_downgrades(tmp_path):
    """ADR 0075/#141: 0024 → 0025 adds the pause artifact store and digest columns; the downgrade removes them
    again and keeps the runs."""
    engine = make_engine(f"sqlite:///{tmp_path / 'pause.db'}")
    migrate(engine, "0024")
    with engine.begin() as conn:
        _seed_run(conn, "kept", status="needs_approval")
    migrate(engine)
    pause_fields = {"pause_store", "pause_digest", "agent_state_digest"}
    with engine.connect() as conn:
        assert pause_fields <= {c["name"] for c in inspect(conn).get_columns("runs")}
    cfg = alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0024")
    with engine.connect() as conn:
        assert not pause_fields & {c["name"] for c in inspect(conn).get_columns("runs")}
        assert conn.exec_driver_sql("SELECT id FROM runs").scalars().all() == ["kept"]
    engine.dispose()


def _seed_cancel_migration_children(conn, blob: bytes) -> None:
    """Populate every child table of ``runs``/``steps`` at revision 0021 (incl. a large artifact chunk)."""
    conn.execute(text("INSERT INTO runs (id, project, loop, status) VALUES ('r1', 'p', 'l', 'pass')"))
    conn.execute(text("INSERT INTO steps (run_id, idx, name, type, status) VALUES ('r1', 0, 'a', 'shell', 'pass')"))
    conn.execute(text("INSERT INTO step_usage (run_id, step_idx, model) VALUES ('r1', 0, 'm')"))
    conn.execute(text("INSERT INTO review_results (run_id, step_idx, verdict) VALUES ('r1', 0, 'approved')"))
    conn.execute(text("INSERT INTO review_findings (run_id, step_idx, seq, text) VALUES ('r1', 0, 0, 'finding')"))
    conn.execute(
        text(
            "INSERT INTO review_acceptance (run_id, step_idx, seq, criterion, status)"
            " VALUES ('r1', 0, 0, 'criterion', 'met')"
        )
    )
    conn.execute(text("INSERT INTO verify_checks (run_id, step_idx, seq, name, ok) VALUES ('r1', 0, 0, 'check', 1)"))
    conn.execute(text("INSERT INTO approvals (run_id, status, reason) VALUES ('r1', 'pending', 'gate')"))
    conn.execute(text("INSERT INTO approval_permissions (run_id, seq, permission) VALUES ('r1', 0, 'push')"))
    conn.execute(text("INSERT INTO run_vars (run_id, scope, name, type, value) VALUES ('r1', 'vars', 'x', 'str', 'y')"))
    conn.execute(
        text("INSERT INTO run_events (run_id, seq, ts, kind) VALUES ('r1', 1, '2026-12-17T00:00:00Z', 'run_start')")
    )
    conn.execute(
        text(
            "INSERT INTO run_artifacts (run_id, kind, path, created_at)"
            " VALUES ('r1', 'report', '/tmp/report', '2026-12-17T00:00:00Z')"
        )
    )
    conn.execute(
        text("INSERT INTO run_checkpoints (run_id, step_idx, step_name, status) VALUES ('r1', 0, 'a', 'pass')")
    )
    conn.execute(
        text(
            "INSERT INTO decision_requests (id, kind, project, source, run_id, subject, status, requested_by,"
            " requested_at) VALUES ('dr1', 'step_run', 'p', 'run:r1', 'r1', '{}', 'pending', 'run:r1',"
            " '2026-12-17T00:00:00Z')"
        )
    )
    conn.execute(
        text("INSERT INTO run_memory_refs (run_id, memory_id, version, content_hash) VALUES ('r1', 'm1', 1, 'h')")
    )
    conn.execute(text("INSERT INTO spec_snapshots (run_id, data) VALUES ('r1', '{\"spec\": 1}')"))
    conn.execute(
        text("INSERT INTO run_artifact_chunks (run_id, kind, seq, data) VALUES ('r1', 'checkpoint', 0, :data)"),
        {"data": blob},
    )


def _assert_cancel_migration_children(conn, blob: bytes) -> None:
    """All child rows (and the artifact BLOB) are still there after a migration."""
    counts = {
        "steps": 1,
        "step_usage": 1,
        "review_results": 1,
        "review_findings": 1,
        "review_acceptance": 1,
        "verify_checks": 1,
        "approvals": 1,
        "approval_permissions": 1,
        "run_vars": 1,
        "run_events": 1,
        "run_artifacts": 1,
        "run_checkpoints": 1,
        "decision_requests": 1,
        "run_memory_refs": 1,
        "spec_snapshots": 1,
        "run_artifact_chunks": 1,
    }
    for table, expected in counts.items():
        assert conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar() == expected, table
    assert conn.exec_driver_sql("SELECT data FROM run_artifact_chunks WHERE run_id = 'r1'").scalar() == blob
    assert conn.exec_driver_sql("SELECT data FROM spec_snapshots WHERE run_id = 'r1'").scalar() == '{"spec": 1}'


def _seed_auth_migration_children(conn) -> None:
    """Populate the child tables added after revision 0021 (0023/0024)."""
    conn.execute(
        text(
            "INSERT INTO step_records (run_id, step_idx, seq, name, type, status) VALUES ('r1', 0, 0, 'fix', 'agent', 'pass')"
        )
    )
    conn.execute(
        text(
            "INSERT INTO run_memory_gaps (run_id, memory_id, version, reason, noted_at)"
            " VALUES ('r1', 'm2', 1, 'deleted', '2026-12-17T00:00:00Z')"
        )
    )
    conn.execute(
        text(
            "INSERT INTO run_memory_proposals (run_id, seq, step, proposal, scan_verdict, scan_findings, created_at)"
            " VALUES ('r1', 0, 'a', '{}', 'clean', '[]', '2026-12-17T00:00:00Z')"
        )
    )
    conn.execute(
        text(
            "INSERT INTO run_memory_tokens (token_hash, run_id, created_at, expires_at)"
            " VALUES ('hash1', 'r1', '2026-12-17T00:00:00Z', '2026-12-18T00:00:00Z')"
        )
    )


def _assert_auth_migration_children(conn, blob: bytes) -> None:
    """Every child row of ``runs``/``steps`` (incl. the 0023/0024 tables and artifact BLOB) survived."""
    _assert_cancel_migration_children(conn, blob)
    for table in ("step_records", "run_memory_gaps", "run_memory_proposals", "run_memory_tokens"):
        assert conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar() == 1, table


def test_migration_0022_preserves_children_and_downgrades_canceled(tmp_path):
    """ADR 0098: 0021 → 0022 keeps every child row (incl. a large artifact BLOB) via in-database copies; the
    downgrade maps `canceled` back to `error` and keeps the rows."""
    blob = b"\x00\x01checkpoint-bytes" * (1024 * 64)  # ~1 MiB like a real run_artifact_chunks row
    engine = make_engine(f"sqlite:///{tmp_path / 'cancel.db'}")
    migrate(engine, "0021")
    with engine.begin() as conn:
        _seed_cancel_migration_children(conn, blob)
    migrate(engine)
    with engine.connect() as conn:
        assert {"cancel_requested_at", "cancel_requested_by", "cancel_requested_note"} <= {
            c["name"] for c in inspect(conn).get_columns("runs")
        }
        _assert_cancel_migration_children(conn, blob)
    with engine.begin() as conn:
        conn.execute(text("UPDATE runs SET status = 'canceled' WHERE id = 'r1'"))
        conn.execute(text("UPDATE steps SET status = 'canceled' WHERE run_id = 'r1'"))
    cfg = alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0021")
    with engine.connect() as conn:
        assert "cancel_requested_at" not in {c["name"] for c in inspect(conn).get_columns("runs")}
        assert conn.exec_driver_sql("SELECT status FROM runs WHERE id = 'r1'").scalar() == "error"
        assert conn.exec_driver_sql("SELECT status FROM steps WHERE run_id = 'r1'").scalar() == "error"
        _assert_cancel_migration_children(conn, blob)
    engine.dispose()


def test_migration_0027_preserves_children_and_downgrades_auth(tmp_path):
    """ADR 0035/#543: 0026 → 0027 keeps every child row (incl. a large artifact BLOB) via in-database copies;
    the downgrade maps `auth` back to `environment` and keeps the rows."""
    blob = b"\x00\x01checkpoint-bytes" * (1024 * 64)  # ~1 MiB like a real run_artifact_chunks row
    engine = make_engine(f"sqlite:///{tmp_path / 'auth.db'}")
    migrate(engine, "0026")
    with engine.begin() as conn:
        _seed_cancel_migration_children(conn, blob)
        _seed_auth_migration_children(conn)
    migrate(engine)
    with engine.connect() as conn:
        _assert_auth_migration_children(conn, blob)
    with engine.begin() as conn:
        conn.execute(text("UPDATE runs SET status = 'fail', failure_kind = 'auth' WHERE id = 'r1'"))
        conn.execute(text("UPDATE steps SET status = 'fail', failure_kind = 'auth' WHERE run_id = 'r1'"))
        conn.execute(text("UPDATE step_records SET status = 'fail', failure_kind = 'auth' WHERE run_id = 'r1'"))
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT failure_kind FROM runs WHERE id = 'r1'").scalar() == "auth"
    cfg = alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0026")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT failure_kind FROM runs WHERE id = 'r1'").scalar() == "environment"
        assert conn.exec_driver_sql("SELECT failure_kind FROM steps WHERE run_id = 'r1'").scalar() == "environment"
        assert (
            conn.exec_driver_sql("SELECT failure_kind FROM step_records WHERE run_id = 'r1'").scalar() == "environment"
        )
        _assert_auth_migration_children(conn, blob)
    engine.dispose()


def test_artifact_writer_lock_uses_advisory_lock_on_postgres_only():
    """Concurrent chunk writers of one artifact are serialised by an advisory xact lock on PostgreSQL;
    SQLite's ``BEGIN IMMEDIATE`` already serialises writers, so no extra statement is issued."""
    import contextlib
    from types import SimpleNamespace
    from typing import Any, cast

    class FakeConn:
        def __init__(self, dialect_name: str):
            self.dialect = SimpleNamespace(name=dialect_name)
            self.calls: list[tuple[Any, Any]] = []

        def execute(self, statement, params=None):
            self.calls.append((str(statement), params))

    def make_store(conn: FakeConn) -> SqlRunStore:
        store = object.__new__(SqlRunStore)

        @contextlib.contextmanager
        def write_tx():
            yield conn

        cast(Any, store).write_tx = write_tx
        return store

    for dialect_name, lock_expected in (("postgresql", True), ("sqlite", False)):
        conn = FakeConn(dialect_name)
        store = make_store(conn)
        store.artifact_put("r1", "workspace-bundle", [b"a", b"b"])
        statements = [sql for sql, _ in conn.calls]
        if lock_expected:
            assert statements[0].startswith("SELECT pg_advisory_xact_lock(")
            assert conn.calls[0][1] == {"run_id": "r1", "kind": "workspace-bundle"}
            assert statements[1].startswith("DELETE FROM run_artifact_chunks")
            assert statements[2].startswith("INSERT INTO run_artifact_chunks")
            assert len(statements) == 3
        else:
            assert statements[0].startswith("DELETE FROM run_artifact_chunks")
            assert statements[1].startswith("INSERT INTO run_artifact_chunks")
            assert len(statements) == 2

        conn.calls.clear()
        store.artifact_delete("r1", "workspace-bundle")
        statements = [sql for sql, _ in conn.calls]
        if lock_expected:
            assert statements[0].startswith("SELECT pg_advisory_xact_lock(")
            assert conn.calls[0][1] == {"run_id": "r1", "kind": "workspace-bundle"}
            assert statements[1].startswith("DELETE FROM run_artifact_chunks")
            assert len(statements) == 2
        else:
            assert statements[0].startswith("DELETE FROM run_artifact_chunks")
            assert len(statements) == 1
