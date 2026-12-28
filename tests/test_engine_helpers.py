"""Engine helpers: record persistence (store write: indentation + redaction) and abort-status mapping."""

import json
import logging

import pytest
from helpers import stored_run

from fabrikant import engine

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


def test_persist_redacts(runs_dir, monkeypatch):
    engine.STORE.create("p", "r2", {"id": "r2", "loop": "l", "status": "running", "note": "secret"})

    # Redaction happens in the store (runstore_sql.redact_run_record) — patch there, not in engine.
    # In place, like the real `redact_run_record` (the return value is ignored).
    def _fake_redact(r):
        r["note"] = "***"

    monkeypatch.setattr("fabrikant.runstore_sql.redact_run_record", _fake_redact)
    engine._persist("p", "r2", {"id": "r2", "loop": "l", "status": "running", "note": "secret"})
    assert stored_run("r2", "p")["note"] == "***"


def test_abort_status_mapping():
    assert engine._ABORT_STATUS == {"fail": "fail", "timeout": "fail", "error": "error"}


@pytest.mark.parametrize("cmd", ["true", "false"])
def test_run_reaped_before_final_write_keeps_reaper_outcome(runs_dir, projects_dir, monkeypatch, cmd):
    """Reaper/stale check finishes the run before the final write (running → error, chain and
    alerts booked there): the engine does not overwrite the record and books nothing twice."""
    (projects_dir / "reaped.fabrikant.yaml").write_text(
        f"name: reaped\nroot: /tmp\nloops:\n  t:\n    steps:\n      - type: shell\n        cmd: '{cmd}'\n"
    )
    real_finish = engine._finish_workdir

    def finish_and_reap(rn, *, paused):
        real_finish(rn, paused=paused)
        engine.STORE.reap(rn.project, rn.run_id, error="stale")

    booked: list[str] = []
    monkeypatch.setattr(engine, "_finish_workdir", finish_and_reap)
    monkeypatch.setattr(engine.retry_chains, "on_run_finished_safe", lambda *a: booked.append("chain") or {})
    monkeypatch.setattr(engine, "_notify", lambda *a, **k: booked.append("notify") or [])

    rec = engine.run_loop("reaped", "t")

    on_disk = stored_run(rec["id"], "reaped")
    assert rec["status"] == on_disk["status"] == "error" and on_disk["error"] == "stale"
    assert booked == []


def test_fail_queued_record_leaves_started_run(runs_dir, monkeypatch):
    """Race: read as queued, run_loop takes over the placeholder (running) before the write —
    the running run is not overwritten with error."""
    engine.STORE.create("p", "r1", {"id": "r1", "loop": "l", "status": "running", "note": "live"})
    monkeypatch.setattr(engine, "get_run", lambda run_id, project: {"id": run_id, "status": "queued"})
    engine._fail_queued_record("p", "r1", "Worker start failed")
    assert stored_run("r1", "p")["status"] == "running"


def test_run_record_omits_sandbox_when_loop_image_unresolved(runs_dir, projects_dir, tmp_path, monkeypatch):
    """An unresolvable loop image leaves the run's sandbox unknown instead of claiming the process config."""
    for var in (
        "FABRIKANT_SANDBOX",
        "FABRIKANT_SANDBOX_RUNTIME",
        "FABRIKANT_SANDBOX_IMAGE",
        "FABRIKANT_SANDBOX_IMAGE_NODE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "docker")
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE", "base:1")
    spec = {"sandbox": {"image": "node"}, "loops": {"l": {"steps": []}}}
    from fabrikant.engine import RunStart

    rec, run_id, _ = engine._init_record(spec, {"steps": []}, RunStart("p", "l", run_id="r1"), tmp_path)
    assert run_id == "r1" and "sandbox" not in rec
    assert "sandbox" not in stored_run("r1", "p")


def test_dispatch_unknown_connection_fails_as_environment():
    """Step with an unknown `connection:` → environment error instead of a crash (ADR 0052)."""
    from fabrikant.engine import _dispatch_step
    from fabrikant.failures import FailureKind

    res = _dispatch_step({}, {"type": "agent", "connection": "does-not-exist", "prompt": "x"}, lambda *_: None)
    assert res["ok"] is False and "unbekannt" in res["summary"]
    assert res["failure_kind"] == FailureKind.ENVIRONMENT.value


def test_dispatch_legacy_claude_connection_without_auth_mode_fails_as_environment(caplog):
    """An existing claude_code connection with a secret but empty auth_mode fails before dispatch,
    naming the connection and setting, and never exposing the secret."""
    from fabrikant import connections
    from fabrikant.connections import AuthMode, Connection, ConnectionKind
    from fabrikant.engine import _dispatch_step
    from fabrikant.failures import FailureKind

    secret = "sk-ant-oat01-legacy-secret"
    connections.save_connection(
        Connection(
            "legacy-claude",
            ConnectionKind.AGENT,
            "claude_code",
            model="sonnet",
            secret=secret,
            auth_mode=AuthMode.SUBSCRIPTION,
        )
    )
    with connections._store().write_tx() as db:
        db.execute(
            connections.update(connections.connections_table)
            .where(connections.connections_table.c.name == "legacy-claude")
            .values(auth_mode="")
        )
    connections._invalidate()
    calls = []
    with caplog.at_level(logging.INFO):
        res = _dispatch_step(
            {}, {"type": "agent", "connection": "legacy-claude", "prompt": "x"}, lambda *_: calls.append(1)
        )
    assert calls == []
    assert res["ok"] is False and res["failure_kind"] == FailureKind.ENVIRONMENT.value
    text = json.dumps(res)
    assert "legacy-claude" in text and "auth_mode" in text and secret not in text
    assert secret not in caplog.text


def test_run_start_defaults_and_hides_lease_token_from_repr():
    """RunStart holds the run-start values with run_loop's defaults; the lease token stays out of its repr."""
    import dataclasses

    import pytest

    from fabrikant.engine import RunStart

    start = RunStart("project", "loop")
    assert (start.trigger, start.note, start.resume_id, start.initial_vars, start.run_id) == (
        "manual",
        "",
        None,
        None,
        None,
    )
    assert (start.held_scope, start.actor, start.attempt, start.retry_of, start.chain_key, start.replay_of) == (
        None,
        None,
        0,
        "",
        "",
        "",
    )
    assert (start.lease_token, start.record_claimed, start.claim_held, start.nested_under) == ("", False, False, "")

    with_token = RunStart("project", "loop", lease_token="secret-token")
    assert "secret-token" not in repr(with_token)
    assert "lease_token" not in repr(with_token)
    with pytest.raises(dataclasses.FrozenInstanceError):
        start.trigger = "cron"  # type: ignore[misc]
