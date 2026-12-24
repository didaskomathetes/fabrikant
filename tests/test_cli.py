"""CLI: list, validate, run, runs, approve, reject, agent-env, chat, alert, main()."""

from __future__ import annotations

import argparse
import getpass
import json
import os

import pytest
from helpers import put_run, stored_run

from fabrikant import cli, config, engine_worker, retry_chains
from fabrikant import runs as runs_mod
from fabrikant.engine import EnqueueError
from fabrikant.messages import de as messages_de
from fabrikant.messages import en as messages_en
from fabrikant.runstore import RunStoreError

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


def _write_spec(projects_dir, name="p", root=None, loops=None):
    """Write a minimal valid spec."""
    root = root or projects_dir.parent / "proj"
    root.mkdir(parents=True, exist_ok=True)
    loops = loops or {"l": {"steps": [{"type": "shell", "cmd": "true"}]}}
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {root}\nloops:\n"
        + "\n".join(
            f"  {ln}:\n    steps:\n" + "\n".join(f"      - {json.dumps(s)}" for s in ldef["steps"])
            for ln, ldef in loops.items()
        )
    )


def _write_run(runs_dir, project, rid, status="pass", loop="l"):
    rec = {"id": rid, "project": project, "loop": loop, "status": status, "started": "2024-01-01T00:00:00Z"}
    put_run(project, rec)
    return rec


# ---------------------------------------------------------------- list
def test_cmd_list(projects_dir, tmp_path, capsys):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    cli.cmd_list(None)
    out = capsys.readouterr().out
    assert "p" in out
    assert "l" in out


def test_cmd_list_with_error(projects_dir, capsys):
    (projects_dir / "bad.fabrikant.yaml").write_text("name: bad\nroot: /nonexistent-xyz\nloops: {}\n")
    cli.cmd_list(None)
    out = capsys.readouterr().out
    assert "✖" in out


# ---------------------------------------------------------------- validate
def _validate_args(specs=None, offline=False):
    """argparse namespace like `fabrikant validate` (main() sets both attributes)."""
    return argparse.Namespace(specs=specs or [], offline=offline)


def test_cmd_validate_ok(projects_dir, tmp_path, capsys):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    with pytest.raises(SystemExit) as e:
        cli.cmd_validate(_validate_args())
    assert e.value.code == 0
    assert "✔" in capsys.readouterr().out


def test_cmd_validate_error(projects_dir, capsys):
    (projects_dir / "bad.fabrikant.yaml").write_text("name: bad\nroot: /nonexistent-xyz\nloops: {}\n")
    with pytest.raises(SystemExit) as e:
        cli.cmd_validate(_validate_args())
    assert e.value.code == 1
    assert "✖" in capsys.readouterr().out


def test_cmd_validate_files_offline(tmp_path, capsys):
    """CI mode: only the specs passed in, root need not exist."""
    spec = tmp_path / "ci.fabrikant.yaml"
    spec.write_text("name: ci\nroot: /nonexistent-xyz\nloops:\n  l:\n    steps:\n      - {type: shell, cmd: 'true'}\n")
    with pytest.raises(SystemExit) as e:
        cli.main(["validate", "--offline", str(spec)])
    assert e.value.code == 0
    assert "✔ ci" in capsys.readouterr().out


def test_cmd_validate_files_without_offline_checks_root(tmp_path, capsys):
    spec = tmp_path / "ci.fabrikant.yaml"
    spec.write_text("name: ci\nroot: /nonexistent-xyz\nloops:\n  l:\n    steps:\n      - {type: shell, cmd: 'true'}\n")
    with pytest.raises(SystemExit) as e:
        cli.main(["validate", str(spec)])
    assert e.value.code == 1
    assert "root fehlt" in capsys.readouterr().out


def _agent_spec(tmp_path, connection: str):
    spec = tmp_path / "c.fabrikant.yaml"
    spec.write_text(
        f"name: c\nroot: {tmp_path}\nloops:\n  l:\n    steps:\n"
        f"      - {{type: agent, name: dev, connection: {connection}, prompt: x}}\n"
    )
    return spec


def test_cmd_validate_warns_about_same_review_model(tmp_path, capsys):
    spec = tmp_path / "r.fabrikant.yaml"
    spec.write_text(
        f"name: r\nroot: {tmp_path}\nloops:\n  l:\n    steps:\n"
        "      - {type: agent, prompt: x, model: m1}\n"
        "      - {type: review, model: m1}\n"
    )
    with pytest.raises(SystemExit) as e:
        cli.main(["validate", "--offline", str(spec)])
    assert e.value.code == 0
    assert "⚠ r: loop l step 1" in capsys.readouterr().out


def test_cmd_validate_warns_on_unknown_connection(tmp_path, capsys):
    """An unknown `connection:` is host state → warning, no error exit (ADR 0052)."""
    with pytest.raises(SystemExit) as e:
        cli.main(["validate", str(_agent_spec(tmp_path, "ocx"))])
    assert e.value.code == 0
    assert "⚠ c: l/dev: Agent-Verbindung 'ocx' unbekannt" in capsys.readouterr().out


def test_cmd_validate_warns_on_unknown_keys(tmp_path, capsys):
    """Unknown keys have no effect → warning, exit code unchanged."""
    spec = tmp_path / "u.fabrikant.yaml"
    spec.write_text("name: u\nroot: /x\nloops:\n  l:\n    steps:\n      - {type: shell, cmd: 'true', sandboxd: true}\n")
    with pytest.raises(SystemExit) as e:
        cli.main(["validate", "--offline", str(spec)])
    assert e.value.code == 0
    assert "⚠ u: unbekannter Spec-Schlüssel loops/l/steps/0: sandboxd (wird ignoriert)" in capsys.readouterr().out


def test_cmd_validate_offline_skips_connection_check(tmp_path, capsys, monkeypatch):
    from fabrikant import connections

    monkeypatch.setattr(connections, "unknown_references", lambda spec: pytest.fail("offline: no host check"))
    with pytest.raises(SystemExit) as e:
        cli.main(["validate", "--offline", str(_agent_spec(tmp_path, "ocx"))])
    assert e.value.code == 0


def test_cmd_validate_survives_unreachable_connection_store(tmp_path, capsys, monkeypatch):
    from fabrikant import connections

    def boom(spec):
        raise RuntimeError("db down")

    monkeypatch.setattr(connections, "unknown_references", boom)
    with pytest.raises(SystemExit) as e:
        cli.main(["validate", str(_agent_spec(tmp_path, "oc"))])
    assert e.value.code == 0
    assert "Verbindungen nicht prüfbar (db down)" in capsys.readouterr().out


# ---------------------------------------------------------------- run
def test_cmd_run_pass(projects_dir, tmp_path, monkeypatch, capsys):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    calls = []

    def _run_loop(*args, **kwargs):
        calls.append((args, kwargs))
        return {
            "status": "pass",
            "project": "p",
            "loop": "l",
            "id": "r1",
            "steps": [{"name": "s", "type": "shell", "status": "pass", "summary": "ok"}],
        }

    monkeypatch.setattr(
        cli,
        "run_loop",
        _run_loop,
    )
    with pytest.raises(SystemExit) as e:
        cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "", "var": []})())
    assert e.value.code == 0
    assert "PASS" in capsys.readouterr().out
    assert calls[0][1]["held_scope"] == "p"
    free = cli.claim_run("p", "other")
    assert free is not None, "claim must be released after the run"
    free.release()


def test_cmd_run_rejects_busy_lock(projects_dir, tmp_path, monkeypatch, capsys):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    lock = cli.claim_run("p", "other")  # spec without a repo → max_parallel 1 (ADR 0028)
    assert lock is not None
    try:
        with pytest.raises(SystemExit) as e:
            cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "", "var": []})())
        assert e.value.code == 1
        out = capsys.readouterr().out
        assert "läuft bereits" in out
        assert "exclusive_group" in out  # also names the exclusive_group block reason
    finally:
        lock.release()


def test_cmd_run_needs_approval(projects_dir, tmp_path, monkeypatch, capsys):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    monkeypatch.setattr(
        cli,
        "run_loop",
        lambda *a, **k: {
            "status": "needs_approval",
            "project": "p",
            "loop": "l",
            "id": "r1",
            "steps": [],
            "approval": {"what": "task"},
        },
    )
    with pytest.raises(SystemExit) as e:
        cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "", "var": []})())
    assert e.value.code == 1
    assert "was" in capsys.readouterr().out


def test_cmd_run_bad_var(projects_dir, tmp_path, monkeypatch, capsys):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    with pytest.raises(SystemExit) as e:
        cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "", "var": ["noequals"]})())
    assert e.value.code == 1
    assert "K=V" in capsys.readouterr().out


def test_cmd_run_exception(projects_dir, tmp_path, monkeypatch, capsys):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")

    def _boom(*a, **k):
        raise RuntimeError("broken")

    monkeypatch.setattr(cli, "run_loop", _boom)
    with pytest.raises(SystemExit) as e:
        cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "", "var": []})())
    assert e.value.code == 1
    assert "broken" in capsys.readouterr().out


def test_cmd_run_enqueues_in_dispatcher_mode(projects_dir, tmp_path, runs_dir, monkeypatch, capsys):
    """Dispatcher mode (ADR 0102): `fabrikant run` only enqueues — like every other start path the CLI
    never executes the run in its own process; the dispatcher claims the queued record and runs it."""
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    monkeypatch.setenv(config.EXECUTION_ENV, config.EXECUTION_DISPATCHER)
    monkeypatch.setattr(cli, "run_loop", lambda *a, **k: pytest.fail("the CLI must not execute the run"))
    with pytest.raises(SystemExit) as e:
        cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "n", "var": ["k=v"]})())
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "Warteschlange" in out  # the suite runs with FABRIKANT_LANG=de (conftest)
    [rec] = runs_mod.list_runs("p", limit=None)
    assert rec["status"] == "queued" and rec["trigger"] == "cli"
    assert rec["queued_vars"] == {"k": "v"} and rec["note"] == "n"
    assert rec["id"] in out  # the message names the run to follow
    # The queued record is the only one and it was never claimed (a claimed run is `running`).
    assert [r["status"] for r in runs_mod.list_runs("p", limit=None)] == ["queued"]


def test_cmd_run_enqueue_failure_is_a_cli_error(projects_dir, tmp_path, runs_dir, monkeypatch, capsys):
    """A failure before any write (worker start, store write) is a CLI error with exit 1 and no
    traceback; programming errors stay visible (next test)."""
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    monkeypatch.setenv(config.EXECUTION_ENV, config.EXECUTION_DISPATCHER)

    def attempt(error):
        def boom(*a, **k):
            raise error

        monkeypatch.setattr(cli, "start_priority_run", boom)
        with pytest.raises(SystemExit) as e:
            cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "", "var": []})())
        assert e.value.code == 1
        assert str(error) in capsys.readouterr().out

    attempt(EnqueueError("worker start failed"))
    attempt(RunStoreError("store down"))


def _store_that_fails_after_write(monkeypatch, after=None):
    """Wrap the store so write() commits, optionally runs ``after(project, run_id, record)``,
    and then reports a RunStoreError — the reachable partial-failure state."""
    real = engine_worker.STORE

    class WriteThenFail:
        def write(self, project, run_id, record, **kwargs):
            written = real.write(project, run_id, record, **kwargs)
            if after is not None:
                after(project, run_id, written)
            raise RunStoreError("store write reported failure after commit")

        def __getattr__(self, name):
            return getattr(real, name)

    monkeypatch.setattr(engine_worker, "STORE", WriteThenFail())


def test_cmd_run_enqueue_partial_failure_reports_persisted_run(projects_dir, tmp_path, runs_dir, monkeypatch, capsys):
    """Record persisted, then the store reports a failure: the run exists and stays claimable,
    so the CLI reports its actual queued status with its id instead of a failure."""
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    monkeypatch.setenv(config.EXECUTION_ENV, config.EXECUTION_DISPATCHER)
    _store_that_fails_after_write(monkeypatch)

    with pytest.raises(SystemExit) as e:
        cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "", "var": []})())
    assert e.value.code == 0
    out = capsys.readouterr().out
    rec = runs_mod.list_runs("p", limit=None)[0]
    assert rec["status"] == "queued"
    assert rec["id"] in out
    assert "queued" in out and "Warteschlange" in out


def test_cmd_run_enqueue_partial_failure_reports_actual_status(projects_dir, tmp_path, runs_dir, monkeypatch, capsys):
    """The dispatcher may claim or finish the record before the CLI reads it back: the output
    reports the store's actual status, not a stale queued or failed state."""
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    monkeypatch.setenv(config.EXECUTION_ENV, config.EXECUTION_DISPATCHER)

    def claim(project, run_id, _record):
        rec = stored_run(run_id, project)
        put_run(project, {**rec, "status": "running"})

    _store_that_fails_after_write(monkeypatch, after=claim)
    with pytest.raises(SystemExit) as e:
        cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "", "var": []})())
    assert e.value.code == 0
    out = capsys.readouterr().out
    rec = runs_mod.list_runs("p", limit=None)[0]
    assert rec["status"] == "running"
    assert rec["id"] in out
    assert "running" in out


def test_cmd_run_enqueue_partial_failure_reports_failed_record(projects_dir, tmp_path, runs_dir, monkeypatch, capsys):
    """A persisted record that ends up failed before the CLI reads it back is reported with its
    id and failed status, exits non-zero, and stays failed in the store (never left queued)."""
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    monkeypatch.setenv(config.EXECUTION_ENV, config.EXECUTION_DISPATCHER)

    def fail(project, run_id, _record):
        rec = stored_run(run_id, project)
        put_run(project, {**rec, "status": "error"})

    _store_that_fails_after_write(monkeypatch, after=fail)
    with pytest.raises(SystemExit) as e:
        cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "", "var": []})())
    assert e.value.code != 0
    out = capsys.readouterr().out
    [rec] = runs_mod.list_runs("p", limit=None)
    assert rec["status"] == "error"
    assert rec["id"] in out
    assert "error" in out
    assert "Warteschlange" not in out


def test_report_enqueue_error_failed_record_exits_1(projects_dir, runs_dir, capsys):
    """A persisted record in a failed status still reports the enqueue error and exits 1."""
    _write_run(runs_dir, "p", "r1", status="error")
    with pytest.raises(SystemExit) as e:
        cli._report_enqueue_error("p", "l", "r1", RunStoreError("store down"))
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "r1" in out and "error" in out and "store down" in out


def test_cmd_run_enqueue_lets_programming_errors_surface(projects_dir, tmp_path, runs_dir, monkeypatch):
    """A TypeError or unexpected RuntimeError from the enqueue call is a bug, not a run failure:
    it must not become a CLI error."""
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    monkeypatch.setenv(config.EXECUTION_ENV, config.EXECUTION_DISPATCHER)

    for error in (TypeError("bad call"), RuntimeError("engine bug")):

        def boom(*a, _error=error, **k):
            raise _error

        monkeypatch.setattr(cli, "start_priority_run", boom)
        with pytest.raises(type(error)):
            cli.cmd_run(type("A", (), {"project": "p", "loop": "l", "note": "", "var": []})())


# ---------------------------------------------------------------- runs
def test_cmd_runs(runs_dir, capsys):
    _write_run(runs_dir, "p", "r1", "pass")
    _write_run(runs_dir, "p", "r2", "fail")
    cli.cmd_runs(type("A", (), {"project": "p", "limit": 30, "runs_cmd": None})())
    out = capsys.readouterr().out
    assert "r1" in out
    assert "r2" in out
    # Error class only on failed runs; existing records without the field = unknown (ADR 0035)
    lines = {line.split()[0]: line for line in out.splitlines()}
    assert lines["r2"].endswith("[unknown]")
    assert "[" not in lines["r1"]


# ---------------------------------------------------------------- resume / approve / reject
def test_record_decision_not_found(runs_dir, capsys):
    assert "nicht gefunden" in cli._record_decision("p", "nope", True)


def test_record_decision_wrong_status(runs_dir, capsys):
    _write_run(runs_dir, "p", "r1", "pass")
    assert "nicht needs_approval" in cli._record_decision("p", "r1", True)


def test_record_decision_reject(runs_dir, capsys):
    _write_run(runs_dir, "p", "r1", "needs_approval")
    out = cli._record_decision("p", "r1", False)
    assert "abgelehnt" in out
    assert stored_run("r1", "p")["status"] == "rejected"


def test_record_decision_reject_updates_retry_chain(runs_dir, monkeypatch, capsys):
    _write_run(runs_dir, "p", "r1", "needs_approval")
    ended = []
    monkeypatch.setattr(retry_chains, "record_run_end", lambda project, run: ended.append((project, run["status"])))
    cli._record_decision("p", "r1", False)
    assert ended == [("p", "rejected")]


def test_record_decision_approve(runs_dir, projects_dir, tmp_path, monkeypatch, capsys):
    """ADR 0099 (#605): an approval is only recorded (``approval_queued``) — the CLI never executes the run."""
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    _write_run(runs_dir, "p", "r1", "needs_approval", loop="l")

    def _boom(*a, **k):
        raise AssertionError("the CLI must not execute the resumed run")

    monkeypatch.setattr(cli, "run_loop", _boom)
    out = cli._record_decision("p", "r1", True)
    assert "gespeichert" in out
    rec = stored_run("r1", "p")
    assert rec["status"] == "needs_approval"  # not resumed here: the server's worker picks it up
    assert rec.get("approval_queued") and rec.get("approved_by")


def test_record_decision_approve_with_pr_vars(runs_dir, projects_dir, tmp_path, monkeypatch, capsys):
    """Approval with PR vars is recorded queued (ADR 0099) — no claim, no execution in the CLI."""
    _write_spec(
        projects_dir, "p", root=tmp_path / "proj", loops={"approval": {"steps": [{"type": "shell", "cmd": "true"}]}}
    )
    put_run("p", {"id": "r1", "project": "p", "loop": "approval", "status": "needs_approval", "vars": {"pr_number": 5}})

    def _boom(*a, **k):
        raise AssertionError("the CLI must not execute the resumed run")

    monkeypatch.setattr(cli, "run_loop", _boom)
    out = cli._record_decision("p", "r1", True)
    assert "gespeichert" in out
    assert stored_run("r1", "p").get("approval_queued")


def test_cmd_approve_not_found(runs_dir, capsys):
    with pytest.raises(SystemExit) as e:
        cli.cmd_approve(type("A", (), {"run_id": "nope", "project": None})())
    assert e.value.code == 1


def test_cmd_reject_not_found(runs_dir, capsys):
    with pytest.raises(SystemExit) as e:
        cli.cmd_reject(type("A", (), {"run_id": "nope", "project": None})())
    assert e.value.code == 1


def test_cmd_approve_found(runs_dir, projects_dir, tmp_path, monkeypatch, capsys):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    _write_run(runs_dir, "p", "r1", "needs_approval")

    def _boom(*a, **k):
        raise AssertionError("the CLI must not execute the resumed run")

    monkeypatch.setattr(cli, "run_loop", _boom)
    cli.cmd_approve(type("A", (), {"run_id": "r1", "project": "p", "note": None, "wait": False})())
    out = capsys.readouterr().out
    assert "PASS" not in out and "gespeichert" in out
    assert stored_run("r1", "p").get("approval_queued")


def test_cmd_reject_never_executes(runs_dir, projects_dir, tmp_path, monkeypatch, capsys):
    """``fabrikant reject`` (ADR 0099): records the rejection only — the step executor is never called."""
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    _write_run(runs_dir, "p", "r1", "needs_approval")

    def _boom(*a, **k):
        raise AssertionError("the CLI must not execute the run")

    monkeypatch.setattr(cli, "run_loop", _boom)
    cli.cmd_reject(type("A", (), {"run_id": "r1", "project": "p", "note": "no", "wait": False})())
    out = capsys.readouterr().out
    assert "abgelehnt" in out and "gespeichert" not in out
    assert stored_run("r1", "p")["status"] == "rejected"


def test_cmd_approve_wait_follows_run_to_terminal(runs_dir, projects_dir, tmp_path, monkeypatch, capsys):
    """--wait only follows: the server (here: the flipped record) finishes the run, the CLI prints it."""
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    _write_run(runs_dir, "p", "r1", "needs_approval", loop="l")

    def _boom(*a, **k):
        raise AssertionError("the CLI must not execute the resumed run")

    monkeypatch.setattr(cli, "run_loop", _boom)

    def _server_finishes(_seconds):
        put_run(
            "p",
            {
                "id": "r1",
                "project": "p",
                "loop": "l",
                "status": "pass",
                "started": "2024-01-01T00:00:00Z",
                "steps": [{"name": "s", "type": "shell", "status": "pass", "summary": "ok"}],
            },
        )

    monkeypatch.setattr(cli.time, "sleep", _server_finishes)
    cli.cmd_approve(type("A", (), {"run_id": "r1", "project": "p", "note": None, "wait": True})())
    out = capsys.readouterr().out
    assert "gespeichert" in out and "PASS" in out


def test_wait_for_run_vanished(runs_dir, monkeypatch, capsys):
    _write_run(runs_dir, "p", "r1", "running", loop="l")
    monkeypatch.setattr(
        cli.time, "sleep", lambda _s: put_run("p", {"id": "rX", "project": "p", "loop": "l", "status": "pass"})
    )
    # get_run("r1") keeps finding r1 until the record is replaced below; simulate the vanish directly:
    seen = iter([{"id": "r1", "project": "p", "loop": "l", "status": "running"}, None])
    monkeypatch.setattr(cli, "get_run", lambda run_id, project=None: next(seen))
    assert cli._wait_for_run("p", "r1") is None
    assert "nicht gefunden" in capsys.readouterr().out


def test_cmd_approve_wait_reports_still_waiting_and_times_out(runs_dir, monkeypatch, capsys):
    """ADR 0099 finding 4: without a server ``approve --wait`` says it is still waiting and gives up at
    ``--timeout``; the record stays queued for the server to pick up later."""
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    _write_run(runs_dir, "p", "r1", "needs_approval", loop="l")

    class _Clock:
        now = 0.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    monkeypatch.setattr(cli, "time", _Clock())
    monkeypatch.setattr(cli, "WAIT_NOTICE_S", 2.0)
    cli.main(["approve", "r1", "--project", "p", "--wait", "--timeout", "5"])

    out = capsys.readouterr().out
    assert "approval recorded" in out
    assert "after 2s" in out and "after 4s" in out  # periodic "still waiting" notices
    assert "after 5s" in out and "Giving up (timeout)" in out
    assert "PASS" not in out
    rec = stored_run("r1", "p")
    assert rec["status"] == "needs_approval" and rec.get("approval_queued")


def test_cmd_approve_wait_skips_when_nothing_was_recorded(runs_dir, monkeypatch, capsys):
    """ADR 0099 finding 4: no wait starts when the call recorded no decision (e.g. the run is not at a gate)."""
    _write_run(runs_dir, "p", "r1", "pass", loop="l")
    monkeypatch.setattr(cli, "_wait_for_run", lambda *a, **k: pytest.fail("must not wait: nothing recorded"))
    cli.cmd_approve(type("A", (), {"run_id": "r1", "project": "p", "note": None, "wait": True})())
    out = capsys.readouterr().out
    assert "needs_approval" in out and "gespeichert" not in out


# ---------------------------------------------------------------- chat / alert / import
def test_cmd_chat(monkeypatch, capsys):
    seen = {}

    def fake(msg, **kw):
        seen.update(kw)
        return f"echo: {msg}"

    monkeypatch.setattr(cli, "_chat", fake)
    cli.cmd_chat(type("A", (), {"message": ["hello", "world"]})())
    assert "echo: hello world" in capsys.readouterr().out and seen["external_links"] is True


def test_cmd_alert(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_chat_alert_test", lambda p: "alert-ok")
    cli.cmd_alert(type("A", (), {"project": None})())
    assert "alert-ok" in capsys.readouterr().out


def test_cmd_agent_env_scrubs_secrets(monkeypatch, capsys):
    """ADR 0050: `fabrikant agent-env` prints only the allowlist — no secrets."""
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.delenv("FABRIKANT_AGENT_ENV_EXTRA", raising=False)
    cli.cmd_agent_env(None)
    out = capsys.readouterr().out
    assert "PATH=/usr/bin" in out
    assert "GITHUB_TOKEN" not in out


def test_cmd_retry_backfill(monkeypatch, capsys):
    monkeypatch.setattr(
        retry_chains, "backfill_chains", lambda **kw: retry_chains.BackfillSummary(pending=2, exhausted=5, skipped=1)
    )
    cli.cmd_retry_backfill(None)
    assert "2 pending, 5 exhausted, 1 übersprungen" in capsys.readouterr().out


def test_main_retry_backfill(monkeypatch, capsys):
    monkeypatch.setattr(retry_chains, "backfill_chains", lambda **kw: retry_chains.BackfillSummary())
    cli.main(["retry-backfill"])
    assert "0 pending, 0 exhausted, 0 übersprungen" in capsys.readouterr().out


# ---------------------------------------------------------------- main()
def test_main_list(projects_dir, tmp_path, capsys):
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    cli.main(["list"])
    assert "p" in capsys.readouterr().out


def test_main_runs(runs_dir, capsys):
    _write_run(runs_dir, "p", "r1", "pass")
    cli.main(["runs", "--project", "p"])
    assert "r1" in capsys.readouterr().out


def test_main_chat(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_chat", lambda msg, who=None, **_: "chat-ans")
    cli.main(["chat", "hi"])
    assert "chat-ans" in capsys.readouterr().out


@pytest.fixture(params=[OSError("No username set in the environment"), KeyError(10001)], ids=["oserror", "keyerror"])
def no_username(request, monkeypatch):
    """No resolvable username: ``getpass.getuser`` raises as it does without ``USER``/``LOGNAME`` env and without a
    passwd entry for the uid (e.g. in the k8s agent sandbox, issue #469)."""

    def _getuser():
        raise request.param

    monkeypatch.setattr(getpass, "getuser", _getuser)


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX uid fallback")
def test_cli_actor_falls_back_to_the_uid_without_a_username(no_username, monkeypatch):
    """The audit name falls back to the uid instead of crashing every CLI command (issue #469)."""
    monkeypatch.setattr(os, "getuid", lambda: 10001)
    assert cli._cli_actor() == "cli:uid10001"


def test_cli_actor_is_unknown_without_a_username_and_a_uid(no_username, monkeypatch):
    """Non-POSIX (no ``os.getuid``): the audit name is ``cli:unknown``."""
    monkeypatch.delattr(os, "getuid", raising=False)
    assert cli._cli_actor() == "cli:unknown"


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX uid fallback")
def test_cmd_state_records_fallback_actor_without_a_username(no_username, monkeypatch, capsys):
    """The pause/resume/disable path builds its audit actor through ``_cli_actor()`` too —
    a containerized caller without a resolvable username must not crash it (issue #469)."""
    seen = {}
    monkeypatch.setattr(os, "getuid", lambda: 10001)
    monkeypatch.setattr(
        cli.pause, "set_state", lambda project, loop, state, *, until=None, actor="unknown": seen.update(actor=actor)
    )
    monkeypatch.setattr(cli, "runs_waiting_on_decided", lambda *a: [])
    cli.main(["pause", "proj"])
    assert seen["actor"] == "cli:uid10001"
    assert "proj: pause" in capsys.readouterr().out


def test_main_chat_passes_cli_actor(monkeypatch, capsys):
    """Chat commands from the CLI carry the caller (cli:<os-user>) into the audit (ADR 0030)."""
    seen = {}
    monkeypatch.setattr(cli, "_cli_actor", lambda: "cli:anna")
    monkeypatch.setattr(cli, "_chat", lambda msg, who=None, **_: seen.update(who=who) or "ok")
    cli.main(["chat", "hi"])
    assert seen["who"].name == "cli:anna"
    assert seen["who"].allows(cli.auth.ADMIN)


def test_main_chat_run_records_cli_actor(monkeypatch, capsys):
    """Integration: `chat run` passes the CLI actor through to the run start."""
    seen = {}
    monkeypatch.setattr(cli, "_cli_actor", lambda: "cli:anna")
    monkeypatch.setattr(
        "fabrikant.chat._chat_start_run", lambda *a, actor=None, **k: seen.update(actor=actor) or "started"
    )
    monkeypatch.setattr("fabrikant.chat.load_projects", lambda: {"p": {"loops": {"l": {}}}})
    cli.main(["chat", "run", "p", "l"])
    assert seen["actor"] == "cli:anna"


# ---------------------------------------------------------------- _print_steps
def test_print_steps_marks(capsys):
    rec = {
        "steps": [
            {"name": "a", "type": "shell", "status": "pass", "summary": "ok"},
            {"name": "b", "type": "pr", "status": "skipped"},
            {"name": "c", "type": "approval", "status": "waiting"},
            {"name": "d", "type": "shell", "status": "weird"},
        ]
    }
    cli._print_steps(rec)
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["  ✔ a [shell] ok", "  – b [pr] ", "  ⏸ c [approval] ", "  ? d [shell] "]


def test_recorded_approval_stays_rejectable(runs_dir, projects_dir, tmp_path, monkeypatch, capsys):
    """ADR 0099: after a recorded (queued) approval the run is still decidable — a reject wins over the queued
    resume (the server worker re-checks the status before resuming)."""
    _write_spec(projects_dir, "p", root=tmp_path / "proj")
    _write_run(runs_dir, "p", "r1", "needs_approval", loop="l")

    def _boom(*a, **k):
        raise AssertionError("the CLI must not execute the run")

    monkeypatch.setattr(cli, "run_loop", _boom)
    assert "gespeichert" in cli._record_decision("p", "r1", True)
    assert stored_run("r1", "p").get("approval_queued")
    assert "abgelehnt" in cli._record_decision("p", "r1", False, note="changed my mind")
    assert stored_run("r1", "p")["status"] == "rejected"


def test_cmd_agent_env_skips_values_with_newlines(monkeypatch, capsys):
    """A newline in the value would smuggle in EnvironmentFile/--env-file lines."""
    monkeypatch.setenv("FABRIKANT_AGENT_ENV_EXTRA", "BAD,GOOD")
    monkeypatch.setenv("BAD", "x\nINJECTED=1")
    monkeypatch.setenv("GOOD", "ok")
    cli.cmd_agent_env(None)
    cap = capsys.readouterr()
    assert "GOOD=ok" in cap.out and "INJECTED" not in cap.out and "BAD=" not in cap.out
    assert "BAD" in cap.err


@pytest.mark.parametrize("catalog", [messages_de.MESSAGES, messages_en.MESSAGES], ids=["de", "en"])
@pytest.mark.parametrize(
    ("key", "args"),
    [
        # Same argument names as the two call sites in engine.py.
        ("engine.waiting_for_approval_fabrikant_approve", {"sname": "gate", "v2": "my-project", "v3": "run-1"}),
        ("engine.tier_pause_approval_required_fabrikant", {"v1": 1, "v2": "run-1", "v3": "my-project"}),
    ],
    ids=["step", "tier"],
)
def test_approval_hints_print_a_command_the_cli_accepts(monkeypatch, catalog, key, args):
    """The command in a pause message must parse and address the right run and project."""
    seen = []
    monkeypatch.setattr(cli, "cmd_approve", lambda ns: seen.append((ns.run_id, ns.project)))
    command = catalog[key].format(**args).split("`")[1].split()

    cli.main(command[1:])

    assert seen == [("run-1", "my-project")]
