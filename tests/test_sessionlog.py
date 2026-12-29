"""Tests: SQL session log (ADR 0002) — Lifecycle, Redaction, Engine-Wiring, Agent-Events.

The session log lives in the SQL run store (#62): the session is the run, there is no
local ``sessionlog.db`` projection to check."""

import json

from helpers import put_run, stored_run

from fabrikant import secrets, sessionlog
from fabrikant.engine import run_loop
from fabrikant.runstore import sql_store

# Events, checkpoints and artifacts are read through ``session_log_dump``.


def _events(sid):
    return [e["kind"] for e in sessionlog.session_log_dump(sid)["events"]]


def _event_data(sid, kind):
    return [json.loads(e["data"]) for e in sessionlog.session_log_dump(sid)["events"] if e["kind"] == kind]


def _checkpoints(sid):
    return sessionlog.session_log_dump(sid)["checkpoints"]


def _session_log(sid, project="proj", loop="loop", **kwargs):
    """Session log of a stored run (the SQL store hangs the log off the run)."""
    put_run(project, {"id": sid, "loop": loop, "status": "running"})
    return sessionlog.SessionLog(sid, project, loop, **kwargs)


# ---------------------------------------------------------------- Lifecycle
def test_lifecycle():
    lg = _session_log("s1", trigger="cron", spec_hash="abc")
    lg.start()
    lg.event("step_start", step_name="a", step_type="shell")
    lg.event("step_done", step_name="a", step_type="shell", status="pass", duration_s=1.0)
    lg.checkpoint(0, "a", "pass", duration_s=1.0)
    lg.artifact("a", "report", "/tmp/x.md")
    lg.finish("pass")

    assert _events("s1") == ["run_start", "step_start", "step_done", "run_end"]
    assert [(c["step_idx"], c["step_name"], c["status"]) for c in _checkpoints("s1")] == [(0, "a", "pass")]
    artifacts = sessionlog.session_log_dump("s1")["artifacts"]
    assert [(a["kind"], a["path"]) for a in artifacts] == [("report", "/tmp/x.md")]


def test_approval_without_run_end():
    """A paused run logs its approval; the session status is the run status (no own write)."""
    lg = _session_log("s2")
    lg.start()
    lg.event("approval", step_name="a")
    assert _events("s2") == ["run_start", "approval"]


def test_reap_orphaned_run_finishes_sessionlog():
    from fabrikant import runs

    lg = _session_log("orphan-1")
    lg.start()

    assert runs.reap_orphaned_runs() == ["orphan-1"]
    record = stored_run("orphan-1", "proj")
    assert record["status"] == "error"
    assert _events("orphan-1") == ["run_start"]


def test_serve_reaps_before_scheduler(monkeypatch):
    from fabrikant.server import handler as server

    order = []

    class FakeServer:
        def __init__(self, *a):
            pass

        def serve_forever(self):
            raise KeyboardInterrupt

    class FakeSched:
        def __init__(self, *_args):
            pass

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


def test_resume_no_seq_collision():
    # Review M1/L3: resume sets the seq counter, status back to running,
    # no duplicate sessions row.
    lg = _session_log("r1")
    lg.start()
    lg.event("step_start", step_name="a", step_type="shell")
    lg2 = sessionlog.SessionLog("r1", "proj", "loop")
    lg2.start()
    lg2.event("step_done", step_name="a", step_type="shell", status="pass")
    lg2.finish("pass")
    seqs = [e["seq"] for e in sessionlog.session_log_dump("r1")["events"]]
    assert len(seqs) == len(set(seqs)) and seqs == sorted(seqs)  # unique + monotonic
    assert len(seqs) == 5


def test_checkpoint_duplicate_kept():
    # Review M3: append-only — a duplicate checkpoint (step rerun) keeps the old one.
    lg = _session_log("s9")
    lg.start()
    lg.checkpoint(0, "a", "pass", duration_s=1.0)
    lg.checkpoint(0, "a", "pass", duration_s=9.9)
    [checkpoint] = _checkpoints("s9")
    assert json.loads(checkpoint["data"])["duration_s"] == 1.0


# ---------------------------------------------------------------- Redaction
def test_event_data_redacted(monkeypatch):
    monkeypatch.setattr(secrets, "_runtime_secrets", ["hidden-value-123"])
    lg = _session_log("s3")
    lg.start()
    lg.event("step_done", step_name="a", status="pass", output="PASS=hidden-value-123 ok")
    blobs = [e["data"] for e in sessionlog.session_log_dump("s3")["events"]]
    assert blobs and all("hidden-value-123" not in b for b in blobs)


def test_artifact_and_checkpoint_redacted_once_at_emit(monkeypatch):
    """ADR 0091 stage 2: every session-log entry is redacted by the pipeline, not by the channel."""
    monkeypatch.setattr(secrets, "_runtime_secrets", ["hidden-value-123"])
    lg = _session_log("s4")
    lg.start()
    lg.artifact("step-hidden-value-123", "file", "/tmp/hidden-value-123.txt")
    lg.checkpoint(0, "a", "pass", note="hidden-value-123", api_token="plain-but-secret-key")
    dump = json.dumps(sessionlog.session_log_dump("s4"))
    assert "hidden-value-123" not in dump
    [checkpoint] = _checkpoints("s4")
    assert json.loads(checkpoint["data"])["api_token"] == secrets.MASKED_VALUE


def test_usage_counts_survive_key_masking():
    """Token counts are not credentials: the emit-time key masking keeps them (costs.py sums them)."""
    lg = _session_log("s5")
    lg.start()
    usage = {"cache_read_tokens": 3, "cache_write_tokens": 4, "reasoning_tokens": 5, "tokens_in": 6, "tokens_out": 7}
    lg.event("step_done", step_name="a", status="pass", usage=usage)
    [data] = _event_data("s5", "step_done")
    assert data["usage"] == usage


def test_step_finish_token_counts_survive_the_real_session_log():
    """The per-model-call ``tokens`` map is counts, not a credential: emit-time key masking keeps it."""
    from fabrikant.steps import agent

    lg = _session_log("s8")
    lg.start()
    counts = {"input": 10, "output": 2, "cache_read": 7, "cache_write": 1}
    usage = {"prompt_tokens": 10, "completion_tokens": 2}
    agent._record_cost(lg, "a", usage, last={"step_finishes": [{"tokens": counts}, "junk"]})
    [data] = _event_data("s8", "step_finish")
    assert data == {"call": 1, "tokens": counts}


def test_secret_dict_keys_redacted_in_tool_payloads(monkeypatch):
    """Parsed tool-call JSON can carry a secret as a key; the emit redaction covers keys too."""
    monkeypatch.setattr(secrets, "_runtime_secrets", ["hidden-value-123"])
    lg = _session_log("s9")
    lg.start()
    lg.event("tool_call", step_name="a", tool={"call": {"hidden-value-123": "v"}})
    [data] = _event_data("s9", "tool_call")
    assert data == {"tool": {"call": {"[REDACTED]": "v"}}}


def test_non_json_data_is_stringified_before_redaction(monkeypatch):
    monkeypatch.setattr(secrets, "_runtime_secrets", ["hidden-value-123"])

    class Opaque:
        def __str__(self):
            return "obj hidden-value-123"

    lg = _session_log("s6")
    lg.start()
    lg.event("warning", data={"obj": Opaque()})
    [data] = _event_data("s6", "warning")
    assert data == {"data": {"obj": "obj [REDACTED]"}}


def test_shared_pipeline_feeds_every_sink():
    """The session log joins a run's pipeline; sinks see the same stream, unrelated kinds are ignored."""
    from fabrikant.observability import EventPipeline, log_event

    seen = []

    class Recorder:
        def handle(self, event):
            seen.append(event.kind)

    pipeline = EventPipeline([Recorder()])
    lg = _session_log("s7", pipeline=pipeline)
    lg.start()
    pipeline.emit(log_event("a run-log line", lg._correlation))  # not a session kind: no row
    assert seen == [sessionlog.SESSION_EVENT_KIND, "log"]
    assert _events("s7") == ["run_start"]


# ---------------------------------------------------------------- Engine
def _write_spec(projects_dir, tmp_path, name, steps_yaml):
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    body = "\n".join("    " + ln for ln in steps_yaml.strip().splitlines())
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {root}\nloops:\n  s:\n    steps:\n{body}\n"
    )
    return root


def test_engine_writes_sessionlog(projects_dir, tmp_path):
    _write_spec(projects_dir, tmp_path, "slproj", "- name: ok\n  type: shell\n  cmd: echo hi\n")
    rec = run_loop("slproj", "s", trigger="test")
    assert rec["status"] == "pass"
    assert stored_run(rec["id"])["status"] == "pass"
    assert _events(rec["id"]) == ["run_start", "step_start", "step_done", "run_end"]
    assert [(c["step_name"], c["status"]) for c in _checkpoints(rec["id"])] == [("ok", "pass")]


def test_engine_approval_event(projects_dir, tmp_path):
    _write_spec(
        projects_dir,
        tmp_path,
        "gateproj",
        "- name: ok\n  type: shell\n  cmd: echo hi\n- name: gated\n  type: shell\n  cmd: echo x\n  approval: true\n",
    )
    rec = run_loop("gateproj", "s", trigger="test")
    assert rec["status"] == "needs_approval"
    assert stored_run(rec["id"])["status"] == "needs_approval"
    assert "approval" in _events(rec["id"])


# ---------------------------------------------------------------- Agent
class _FakeOpenCode:
    """Fakes the opencode poll stream: 2 polls (running → done), 2 tools."""

    @classmethod
    def create(cls, step, endpoint, model, stale_after):
        return cls(endpoint, model, stale_after=stale_after)

    def __init__(self, endpoint, model, stale_after=900):
        self._seq = iter(
            [
                {
                    "status": "running",
                    "text": "working...",
                    "tools": ["read"],
                    "tokens": {"input": 4, "output": 1},
                    "cost": 0.0,
                },
                {
                    "status": "done",
                    "text": "Done",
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


def test_agent_events_landed(projects_dir, tmp_path, monkeypatch):
    import fabrikant.steps.agent as agent_mod
    from fabrikant.backends import registry

    monkeypatch.setitem(registry.ADAPTERS, "opencode", _FakeOpenCode)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    _write_spec(
        projects_dir,
        tmp_path,
        "agentproj",
        "- name: agent-step\n  type: agent\n  backend: opencode\n"
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Do something\n",
    )
    rec = run_loop("agentproj", "s", trigger="test")
    assert rec["status"] == "pass"
    kinds = _events(rec["id"])
    assert "tool_call" in kinds and "message" in kinds and "cost" in kinds
    tools = [data.get("tool") for data in _event_data(rec["id"], "tool_call")]
    assert tools == ["read", "bash"]  # Dedupe: read only once
    # no double counting: the usage is only in the step_done events (cost events are telemetry)
    usages = [d.get("usage") or {} for d in _event_data(rec["id"], "step_done")]
    assert sum(u.get("prompt_tokens", 0) for u in usages) == 10
    assert sum(u.get("completion_tokens", 0) for u in usages) == 5
    assert sum(u.get("cost_usd", 0.0) for u in usages) == 0.001


def test_the_logged_prompt_is_the_one_the_session_gets(projects_dir, tmp_path, monkeypatch):
    """A backend may add to the prompt for its session (the memory read tools): the log shows that text too."""
    import fabrikant.steps.agent as agent_mod
    from fabrikant.backends import registry

    sent: list[str] = []

    class _Adding(_FakeOpenCode):
        def session_prompt(self, prompt):
            return prompt + " Added by the backend."

        def send_prompt(self, sid, prompt, workdir):
            sent.append(prompt)

    monkeypatch.setitem(registry.ADAPTERS, "opencode", _Adding)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    _write_spec(
        projects_dir,
        tmp_path,
        "agentproj2",
        "- name: agent-step\n  type: agent\n  backend: opencode\n"
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Do something\n",
    )
    rec = run_loop("agentproj2", "s", trigger="test")
    assert sent[0].endswith("Added by the backend.")
    assert [data["text"] for data in _event_data(rec["id"], "prompt")] == sent


class _FlakyTranscriptOpenCode(_FakeOpenCode):
    """The transcript first delivers messages (with a tool part), then temporarily ``[]``."""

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


def test_agent_empty_transcript_poll_does_not_duplicate_tools(projects_dir, tmp_path, monkeypatch):
    import fabrikant.steps.agent as agent_mod
    from fabrikant.backends import registry

    monkeypatch.setitem(registry.ADAPTERS, "opencode", _FlakyTranscriptOpenCode)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    _write_spec(
        projects_dir,
        tmp_path,
        "agentproj3",
        "- name: agent-step\n  type: agent\n  backend: opencode\n"
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Do something\n",
    )
    rec = run_loop("agentproj3", "s", trigger="test")
    assert rec["status"] == "pass"
    tools = [data.get("tool") for data in _event_data(rec["id"], "tool_call")]
    # Poll 1: tool from the message; poll 2 (empty transcript): only the new "bash".
    assert [t["tool"] if isinstance(t, dict) else t for t in tools] == ["read", "bash"]


def test_agent_usage_in_run_record(projects_dir, tmp_path, monkeypatch):
    import fabrikant.steps.agent as agent_mod
    from fabrikant.backends import registry

    monkeypatch.setitem(registry.ADAPTERS, "opencode", _FakeOpenCode)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    _write_spec(
        projects_dir,
        tmp_path,
        "agentproj2",
        "- name: agent-step\n  type: agent\n  backend: opencode\n"
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Do something\n",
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
            [{"status": "done", "text": "Done", "tools": ["bash"], "tool_calls": calls, "tokens": {}, "cost": 0.0}]
        )


def test_agent_trace_records_tool_arguments(projects_dir, tmp_path, monkeypatch):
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
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Do something\n",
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


def test_agent_trace_tool_calls_not_duplicated_across_polls(projects_dir, tmp_path, monkeypatch):
    import fabrikant.steps.agent as agent_mod
    from fabrikant.backends import registry

    monkeypatch.setitem(registry.ADAPTERS, "opencode", _FlakyDetailedOpenCode)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    _write_spec(
        projects_dir,
        tmp_path,
        "agentproj5",
        "- name: agent-step\n  type: agent\n  backend: opencode\n"
        "  endpoint: http://127.0.0.1:9\n  model: fake-model\n  prompt: Do something\n",
    )
    rec = run_loop("agentproj5", "s", trigger="test")
    assert rec["status"] == "pass"
    tools = [data.get("tool") for data in _event_data(rec["id"], "tool_call")]
    assert tools == [{"tool": "read", "input": {"filePath": "a"}}, {"tool": "bash", "input": {"command": "ls"}}]


def test_last_run_start_returns_latest_event_and_handles_missing_or_broken_log(monkeypatch):
    put_run("proj", {"id": "s10", "status": "running"})
    assert sessionlog.last_run_start("s10") is None  # no events yet
    log = sql_store().session_log
    log.event("s10", 1, "2026-12-18T01:00:00+00:00", sessionlog.RUN_START_EVENT, "", "", "", "{}")
    log.event("s10", 2, "2026-12-18T10:00:00+00:00", sessionlog.RUN_START_EVENT, "", "", "", '{"trigger": "approve"}')
    assert sessionlog.last_run_start("s10") == "2026-12-18T10:00:00+00:00"

    class _BrokenLog:
        def last_event_ts(self, *args, **kwargs):
            raise RuntimeError("store down")

    monkeypatch.setattr(sessionlog, "_sql_log", lambda: _BrokenLog())
    assert sessionlog.last_run_start("s10") is None  # read error → best effort fallback


def test_step_progress_from_step_events_and_interrupted_error(monkeypatch):
    from fabrikant.i18n import t

    put_run("proj", {"id": "s11", "status": "running"})
    assert sessionlog.step_progress("s11") == sessionlog.StepProgress()
    assert sessionlog.interrupted_error("reason", "s11") == "reason"  # no step history → bare reason

    lg = _session_log("s12")
    lg.start()
    lg.event("step_start", step_name="develop", step_type="agent")
    assert sessionlog.step_progress("s12") == sessionlog.StepProgress(running_step="develop")
    assert sessionlog.interrupted_error("reason", "s12") == f"reason — {t('runs.interrupted_during', step='develop')}"

    lg.event("step_done", step_name="develop", step_type="agent", status="pass")
    assert sessionlog.step_progress("s12") == sessionlog.StepProgress(last_completed_step="develop")
    assert sessionlog.interrupted_error("reason", "s12") == (
        f"reason — {t('runs.interrupted_last_completed', step='develop')}"
    )

    lg.event("step_start", step_name="test", step_type="shell")
    assert sessionlog.step_progress("s12") == sessionlog.StepProgress(
        last_completed_step="develop", running_step="test"
    )
    assert sessionlog.interrupted_error("reason", "s12") == (
        f"reason — {t('runs.interrupted_last_completed', step='develop')}; {t('runs.interrupted_during', step='test')}"
    )

    monkeypatch.setenv("FABRIKANT_LANG", "de")
    assert sessionlog.interrupted_error("Grund", "s12") == (
        "Grund — zuletzt abgeschlossener Schritt: develop; unterbrochen in Schritt: test"
    )


def test_step_progress_keeps_last_completed_across_repeated_step_start():
    """A resumed run repeats the paused step's step_start: the earlier step_done is still reported (#788)."""
    lg = _session_log("s13")
    lg.start()
    lg.event("step_start", step_name="develop", step_type="agent")
    lg.event("step_done", step_name="develop", step_type="agent", status="pass")
    lg.event("step_start", step_name="test", step_type="shell")
    lg.event("step_start", step_name="test", step_type="shell")  # resumed paused step
    assert sessionlog.step_progress("s13") == sessionlog.StepProgress(
        last_completed_step="develop", running_step="test"
    )


def test_step_progress_handles_broken_log(monkeypatch):
    class _BrokenLog:
        def tail_events(self, *args, **kwargs):
            raise RuntimeError("store down")

    monkeypatch.setattr(sessionlog, "_sql_log", lambda: _BrokenLog())
    assert sessionlog.step_progress("missing") == sessionlog.StepProgress()
    assert sessionlog.interrupted_error("reason", "missing") == "reason"
