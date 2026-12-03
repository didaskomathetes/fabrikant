"""Tests: SQLite Session-Log (ADR 0002) — Schema, Lifecycle, Redaction,
Importer, Engine-Wiring, Agent-Events."""

import json
import sqlite3

import pytest
from helpers import put_run, stored_run

from fabrikant import config, secrets, sessionlog
from fabrikant.engine import run_loop

# The run store matters here: every test runs on each backend (see conftest).
pytestmark = pytest.mark.run_stores


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    """Frisches Session-Log-File pro Test (Global-Connection reset)."""
    monkeypatch.setenv("FABRIKANT_SESSIONLOG", str(tmp_path / "sl" / "test.db"))
    monkeypatch.setattr(sessionlog, "_conn", None)
    yield sessionlog.connect()
    monkeypatch.setattr(sessionlog, "_conn", None)


# Events, checkpoints and artifacts are read through ``session_log_dump`` (both backends). The ``sessions``
# table is the JSON backend's projection of the run; with the SQL store the session is the run itself.


def _events(sid):
    return [e["kind"] for e in sessionlog.session_log_dump(sid)["events"]]


def _event_data(sid, kind):
    return [json.loads(e["data"]) for e in sessionlog.session_log_dump(sid)["events"] if e["kind"] == kind]


def _checkpoints(sid):
    return sessionlog.session_log_dump(sid)["checkpoints"]


def _has_session_table():
    return config.run_store_backend() == config.RUN_STORE_JSON


def _session_log(sid, project="proj", loop="loop", **kwargs):
    """Session log of a stored run (the SQL store hangs the log off the run)."""
    put_run(project, {"id": sid, "loop": loop, "status": "running"})
    return sessionlog.SessionLog(sid, project, loop, **kwargs)


# ---------------------------------------------------------------- Schema
@pytest.mark.run_stores("json")
def test_schema_created(fresh_db):
    tables = {r[0] for r in fresh_db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"sessions", "events", "artifacts", "checkpoints"} <= tables


# ---------------------------------------------------------------- Lifecycle
def test_lifecycle(fresh_db):
    lg = _session_log("s1", trigger="cron", spec_hash="abc")
    lg.start()
    lg.event("step_start", step_name="a", step_type="shell")
    lg.event("step_done", step_name="a", step_type="shell", status="pass", duration_s=1.0)
    lg.checkpoint(0, "a", "pass", duration_s=1.0)
    lg.artifact("a", "report", "/tmp/x.md")
    lg.finish("pass", tokens_in=10, tokens_out=5, cost_usd=0.001)

    if _has_session_table():
        row = fresh_db.execute(
            "SELECT status, tokens_in, tokens_out, cost_usd, source FROM sessions WHERE session_id='s1'"
        ).fetchone()
        assert row == ("pass", 10, 5, 0.001, "native")
    assert _events("s1") == ["run_start", "step_start", "step_done", "run_end"]
    assert [(c["step_idx"], c["step_name"], c["status"]) for c in _checkpoints("s1")] == [(0, "a", "pass")]
    artifacts = sessionlog.session_log_dump("s1")["artifacts"]
    assert [(a["kind"], a["path"]) for a in artifacts] == [("report", "/tmp/x.md")]


def test_set_status_without_run_end(fresh_db):
    lg = _session_log("s2")
    lg.start()
    lg.set_status("needs_approval")
    lg.event("approval", step_name="a")
    if _has_session_table():
        status = fresh_db.execute("SELECT status FROM sessions WHERE session_id='s2'").fetchone()[0]
        assert status == "needs_approval"
    assert _events("s2") == ["run_start", "approval"]


def test_reap_orphaned_run_finishes_sessionlog(fresh_db):
    from fabrikant import runs

    lg = _session_log("orphan-1")
    lg.start()

    assert runs.reap_orphaned_runs() == ["orphan-1"]
    record = stored_run("orphan-1", "proj")
    assert record["status"] == "error"
    assert _events("orphan-1") == ["run_start"]
    if _has_session_table():
        row = fresh_db.execute("SELECT status, finished_at FROM sessions WHERE session_id='orphan-1'").fetchone()
        assert row == ("error", record["finished"])


@pytest.mark.run_stores("json")
def test_finish_orphaned_run_sqlite_error_warns(monkeypatch, capsys):
    def boom():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(sessionlog, "connect", boom)
    sessionlog.finish_orphaned_run("x", "2026-01-01T00:00:00")  # darf nicht werfen
    assert "disk I/O error" in capsys.readouterr().out


@pytest.mark.run_stores("json")
def test_serve_reaps_before_scheduler(monkeypatch):
    from fabrikant import server

    order = []

    class FakeServer:
        def __init__(self, *a):
            pass

        def serve_forever(self):
            raise KeyboardInterrupt

    class FakeSched:
        def start(self):
            order.append("scheduler")

    monkeypatch.setattr(server, "ThreadingHTTPServer", FakeServer)
    monkeypatch.setattr(server, "Scheduler", FakeSched)
    monkeypatch.setattr(server, "reap_orphaned_runs", lambda: order.append("reap") or [])
    monkeypatch.setattr(server, "requeue_approved_runs", lambda: order.append("approved") or [])
    monkeypatch.setattr(server, "requeue_queued_runs", lambda: order.append("queued") or [])
    server.serve(0)
    assert order[0] == "reap"
    assert order.index("scheduler") > order.index("queued")


def test_resume_no_seq_collision(fresh_db):
    # Review M1/L3: Resume setzt den seq-Counter an, Status zurück auf running,
    # keine doppelte sessions-Zeile.
    lg = _session_log("r1")
    lg.start()
    lg.event("step_start", step_name="a", step_type="shell")
    lg.set_status("needs_approval")
    lg2 = sessionlog.SessionLog("r1", "proj", "loop")
    lg2.start()
    lg2.event("step_done", step_name="a", step_type="shell", status="pass")
    lg2.finish("pass")
    seqs = [e["seq"] for e in sessionlog.session_log_dump("r1")["events"]]
    assert len(seqs) == len(set(seqs)) and seqs == sorted(seqs)  # eindeutig + monoton
    assert len(seqs) == 5
    if _has_session_table():
        n = fresh_db.execute("SELECT COUNT(*) FROM sessions WHERE session_id='r1'").fetchone()[0]
        assert n == 1
        status = fresh_db.execute("SELECT status FROM sessions WHERE session_id='r1'").fetchone()[0]
        assert status == "pass"


def test_checkpoint_duplicate_kept(fresh_db):
    # Review M3: append-only — Dup-Checkpoint (Step-Rerun) bleibt das alte.
    lg = _session_log("s9")
    lg.start()
    lg.checkpoint(0, "a", "pass", duration_s=1.0)
    lg.checkpoint(0, "a", "pass", duration_s=9.9)
    [checkpoint] = _checkpoints("s9")
    assert json.loads(checkpoint["data"])["duration_s"] == 1.0


# ---------------------------------------------------------------- Redaction
def test_event_data_redacted(fresh_db, monkeypatch):
    monkeypatch.setattr(secrets, "_runtime_secrets", ["geheim-wert-123"])
    lg = _session_log("s3")
    lg.start()
    lg.event("step_done", step_name="a", status="pass", output="PASS=geheim-wert-123 ok")
    blobs = [e["data"] for e in sessionlog.session_log_dump("s3")["events"]]
    assert blobs and all("geheim-wert-123" not in b for b in blobs)


# ---------------------------------------------------------------- Importer
def _fake_run(sid="old-1", status="pass"):
    return {
        "id": sid,
        "project": "oldproj",
        "loop": "l",
        "trigger": "cron",
        "status": status,
        "spec_hash": "abc",
        "started": "2026-01-01T00:00:00+00:00",
        "finished": "2026-01-01T00:00:10+00:00",
        "steps": [
            {"name": "a", "type": "shell", "status": "pass", "duration_s": 1.0, "summary": "ok"},
            {"name": "b", "type": "shell", "status": "fail", "duration_s": 2.0, "summary": "nope"},
        ],
    }


@pytest.mark.run_stores("json")
def test_import_runs(fresh_db, runs_dir):
    d = runs_dir / "oldproj"
    d.mkdir()
    (d / "old-1.json").write_text(json.dumps(_fake_run()))
    assert sessionlog.import_runs(runs_dir) == 1
    row = fresh_db.execute("SELECT source, status FROM sessions WHERE session_id='old-1'").fetchone()
    assert row == ("import", "pass")
    assert _events("old-1") == ["step_done", "step_done"]
    cps = fresh_db.execute(
        "SELECT step_idx, status FROM checkpoints WHERE session_id='old-1' ORDER BY step_idx"
    ).fetchall()
    assert cps == [(0, "pass")]  # nur der pass-Step wird gecheckpointet
    # Idempotenz
    assert sessionlog.import_runs(runs_dir) == 0


@pytest.mark.run_stores("json")
def test_import_skips_native_sessions(fresh_db, runs_dir):
    lg = sessionlog.SessionLog("native-1", "p", "l")
    lg.start()
    d = runs_dir / "p"
    d.mkdir()
    (d / "native-1.json").write_text(json.dumps(_fake_run(sid="native-1")))
    assert sessionlog.import_runs(runs_dir) == 0
    status = fresh_db.execute("SELECT source, status FROM sessions WHERE session_id='native-1'").fetchone()
    assert status == ("native", "running")


@pytest.mark.run_stores("json")
def test_import_best_effort_connect(fresh_db, runs_dir, monkeypatch):
    # Review M2: Connect-Fehler → 0, keine Exception.
    def _boom(*a, **k):
        raise sqlite3.OperationalError("defekt")

    monkeypatch.setattr(sessionlog, "connect", _boom)
    assert sessionlog.import_runs(runs_dir) == 0


@pytest.mark.run_stores("json")
def test_import_skips_broken_files(fresh_db, runs_dir):
    # Review M2: defekte Dateien werden übersprungen, gute landen.
    d = runs_dir / "oldproj"
    d.mkdir()
    (d / "ok-1.json").write_text(json.dumps(_fake_run(sid="ok-1")))
    (d / "bad-1.json").write_text("{defekt")
    (d / "no-id.json").write_text(json.dumps({"steps": []}))
    assert sessionlog.import_runs(runs_dir) == 1
    row = fresh_db.execute("SELECT source FROM sessions WHERE session_id='ok-1'").fetchone()
    assert row == ("import",)


@pytest.mark.run_stores("json")
def test_import_backfills_usage(fresh_db, runs_dir):
    # Review L6: importierte Sessions tragen die Step-Usage-Summen.
    rec = _fake_run(sid="u-1")
    rec["steps"][0]["usage"] = {"prompt_tokens": 7, "completion_tokens": 3, "cost_usd": 0.002}
    d = runs_dir / "oldproj"
    d.mkdir()
    (d / "u-1.json").write_text(json.dumps(rec))
    assert sessionlog.import_runs(runs_dir) == 1
    row = fresh_db.execute("SELECT tokens_in, tokens_out, cost_usd FROM sessions WHERE session_id='u-1'").fetchone()
    assert row == (7, 3, 0.002)


# ---------------------------------------------------------------- Engine
def _write_spec(projects_dir, tmp_path, name, steps_yaml):
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    body = "\n".join("    " + ln for ln in steps_yaml.strip().splitlines())
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {root}\nloops:\n  s:\n    steps:\n{body}\n"
    )
    return root


def test_engine_writes_sessionlog(fresh_db, projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, "slproj", "- name: ok\n  type: shell\n  cmd: echo hi\n")
    rec = run_loop("slproj", "s", trigger="test")
    assert rec["status"] == "pass"
    assert stored_run(rec["id"])["status"] == "pass"
    if _has_session_table():
        query = "SELECT status, tokens_in, source FROM sessions WHERE session_id=?"
        assert fresh_db.execute(query, (rec["id"],)).fetchone() == ("pass", 0, "native")
    assert _events(rec["id"]) == ["run_start", "step_start", "step_done", "run_end"]
    assert [(c["step_name"], c["status"]) for c in _checkpoints(rec["id"])] == [("ok", "pass")]


def test_engine_approval_event(fresh_db, projects_dir, tmp_path):
    _write_spec(
        projects_dir,
        tmp_path,
        "gateproj",
        "- name: ok\n  type: shell\n  cmd: echo hi\n- name: gated\n  type: shell\n  cmd: echo x\n  approval: true\n",
    )
    rec = run_loop("gateproj", "s", trigger="test")
    assert rec["status"] == "needs_approval"
    assert stored_run(rec["id"])["status"] == "needs_approval"
    if _has_session_table():
        status = fresh_db.execute("SELECT status FROM sessions WHERE session_id=?", (rec["id"],)).fetchone()[0]
        assert status == "needs_approval"
    assert "approval" in _events(rec["id"])


# ---------------------------------------------------------------- Agent
class _FakeOpenCode:
    """Fakes den opencode-Poll-Stream: 2 Polls (running → done), 2 Tools."""

    @classmethod
    def create(cls, step, endpoint, model, stale_after):
        return cls(endpoint, model, stale_after=stale_after)

    def __init__(self, endpoint, model, stale_after=900):
        self._seq = iter(
            [
                {
                    "status": "running",
                    "text": "arbeite...",
                    "tools": ["read"],
                    "tokens": {"input": 4, "output": 1},
                    "cost": 0.0,
                },
                {
                    "status": "done",
                    "text": "Erledigt",
                    "tools": ["read", "bash"],
                    "tokens": {"input": 10, "output": 5},
                    "cost": 0.001,
                },
            ]
        )

    def health(self):
        return True

    def create_task(self, workdir, label, permissions=None):
        return "sess-fake"

    def send_prompt(self, sid, prompt, workdir):
        pass

    def poll(self, sid, workdir):
        return next(self._seq)

    def transcript(self, sid, workdir):
        return []

    def cancel(self, sid, workdir):
        pass


def test_agent_events_landed(fresh_db, projects_dir, tmp_path, monkeypatch):
    import fabrikant.steps.agent as agent_mod
    from fabrikant.backends import registry

    monkeypatch.setitem(registry.ADAPTERS, "opencode", _FakeOpenCode)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    _write_spec(
        projects_dir,
        tmp_path,
        "agentproj",
        "- name: agent-step\n  type: agent\n  backend: opencode\n"
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Mach was\n",
    )
    rec = run_loop("agentproj", "s", trigger="test")
    assert rec["status"] == "pass"
    kinds = _events(rec["id"])
    assert "tool_call" in kinds and "message" in kinds and "cost" in kinds
    tools = [data.get("tool") for data in _event_data(rec["id"], "tool_call")]
    assert tools == ["read", "bash"]  # Dedupe: read nur einmal
    # keine Doppelzählung
    assert sessionlog.session_totals(rec["id"]) == {"tokens_in": 10, "tokens_out": 5, "cost_usd": 0.001}
    if _has_session_table():
        query = "SELECT tokens_in, tokens_out, cost_usd FROM sessions WHERE session_id=?"
        assert fresh_db.execute(query, (rec["id"],)).fetchone() == (10, 5, 0.001)


class _FlakyTranscriptOpenCode(_FakeOpenCode):
    """Transcript liefert erst Messages (mit Tool-Part), dann temporär ``[]``."""

    def __init__(self, endpoint, model, stale_after=900):
        super().__init__(endpoint, model, stale_after)
        self._transcripts = iter(
            [
                [{"info": {"finish": "stop"}, "parts": [{"type": "tool", "tool": "read"}]}],
                [],
            ]
        )

    def transcript(self, sid, workdir):
        return next(self._transcripts, [])


def test_agent_empty_transcript_poll_does_not_duplicate_tools(fresh_db, projects_dir, tmp_path, monkeypatch):
    import fabrikant.steps.agent as agent_mod
    from fabrikant.backends import registry

    monkeypatch.setitem(registry.ADAPTERS, "opencode", _FlakyTranscriptOpenCode)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    _write_spec(
        projects_dir,
        tmp_path,
        "agentproj3",
        "- name: agent-step\n  type: agent\n  backend: opencode\n"
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Mach was\n",
    )
    rec = run_loop("agentproj3", "s", trigger="test")
    assert rec["status"] == "pass"
    tools = [data.get("tool") for data in _event_data(rec["id"], "tool_call")]
    # Poll 1: Tool aus der Message; Poll 2 (leeres Transcript): nur das neue "bash".
    assert [t["tool"] if isinstance(t, dict) else t for t in tools] == ["read", "bash"]


def test_agent_usage_in_run_record(fresh_db, projects_dir, tmp_path, monkeypatch):
    import fabrikant.steps.agent as agent_mod
    from fabrikant.backends import registry

    monkeypatch.setitem(registry.ADAPTERS, "opencode", _FakeOpenCode)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    _write_spec(
        projects_dir,
        tmp_path,
        "agentproj2",
        "- name: agent-step\n  type: agent\n  backend: opencode\n"
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Mach was\n",
    )
    rec = run_loop("agentproj2", "s", trigger="test")
    step = rec["steps"][0]
    assert step["usage"]["provider"] == "opencode"
    assert step["usage"]["prompt_tokens"] == 10
    assert step["usage"]["completion_tokens"] == 5
    assert step["usage"]["cost_usd"] == 0.001


class _ToolCallsOpenCode(_FakeOpenCode):
    """One-shot style backend: no transcript, but `tool_calls` with the arguments next to `tools`."""

    def __init__(self, endpoint, model, stale_after=900):
        super().__init__(endpoint, model, stale_after)
        calls = [{"tool": "bash", "input": {"command": "ls -la"}, "status": "completed"}]
        self._seq = iter(
            [{"status": "done", "text": "Erledigt", "tools": ["bash"], "tool_calls": calls, "tokens": {}, "cost": 0.0}]
        )


def test_agent_trace_records_tool_arguments(fresh_db, projects_dir, tmp_path, monkeypatch):
    """A backend's `tool_calls` (name + arguments) reach the trace instead of the bare tool names."""
    import fabrikant.steps.agent as agent_mod
    from fabrikant.backends import registry

    monkeypatch.setitem(registry.ADAPTERS, "opencode", _ToolCallsOpenCode)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    _write_spec(
        projects_dir,
        tmp_path,
        "agentproj4",
        "- name: agent-step\n  type: agent\n  backend: opencode\n"
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Mach was\n",
    )
    rec = run_loop("agentproj4", "s", trigger="test")
    assert rec["status"] == "pass"
    tools = [data.get("tool") for data in _event_data(rec["id"], "tool_call")]
    assert tools == [{"tool": "bash", "input": {"command": "ls -la"}, "status": "completed"}]


class _FlakyDetailedOpenCode(_FakeOpenCode):
    """Backend with `tool_calls` but no transcript: the first poll still running, then done."""

    def __init__(self, endpoint, model, stale_after=900):
        super().__init__(endpoint, model, stale_after)
        one = {"tool": "read", "input": {"filePath": "a"}}
        two = {"tool": "bash", "input": {"command": "ls"}}
        running = {"status": "running", "text": "", "tools": ["read"], "tool_calls": [one], "tokens": {}, "cost": 0.0}
        done = {"status": "done", "text": "ok", "tools": ["read", "bash"], "tool_calls": [one, two]}
        self._seq = iter([running, {**done, "tokens": {}, "cost": 0.0}])


def test_agent_trace_tool_calls_not_duplicated_across_polls(fresh_db, projects_dir, tmp_path, monkeypatch):
    import fabrikant.steps.agent as agent_mod
    from fabrikant.backends import registry

    monkeypatch.setitem(registry.ADAPTERS, "opencode", _FlakyDetailedOpenCode)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    _write_spec(
        projects_dir,
        tmp_path,
        "agentproj5",
        "- name: agent-step\n  type: agent\n  backend: opencode\n"
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Mach was\n",
    )
    rec = run_loop("agentproj5", "s", trigger="test")
    assert rec["status"] == "pass"
    tools = [data.get("tool") for data in _event_data(rec["id"], "tool_call")]
    assert tools == [{"tool": "read", "input": {"filePath": "a"}}, {"tool": "bash", "input": {"command": "ls"}}]
