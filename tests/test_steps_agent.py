"""Steps: agent (Backend-Dispatcher) — Statuspfade + Timeout-Diagnose.

Regression (Issue #50): ein Agent-Timeout durfte nicht nur "timeout nach
1800s" melden, sondern muss den letzten bekannten Text + die genutzten Tools
zeigen, damit man sieht, worauf die Session gewartet hat.
"""

import json

import pytest

from fabrikant import secrets
from fabrikant.runmodel import FailureKind
from fabrikant.steps import agent as agent_step


class _FakeBackend:
    """AgentBackend-Fake: poll() liefert eine feste Status-Folge (letzter
    Eintrag wird wiederholt, solange der Loop weiterpollt). `transcript`
    liefert eine feste Message-Liste (für den Konversations-Log-Test)."""

    name = "fake"

    def __init__(
        self,
        polls,
        transcript=None,
        *,
        healthy: bool = True,
        diagnosis: str | None = None,
        unhealthy: FailureKind = FailureKind.ENVIRONMENT,
    ):
        self._polls = list(polls)
        self._transcript = list(transcript or [])
        self.cancelled = False
        self._healthy, self._diagnosis, self._unhealthy = healthy, diagnosis, unhealthy

    def health(self) -> bool:
        return self._healthy

    def diagnose(self) -> str | None:
        return self._diagnosis

    def unhealthy_kind(self) -> FailureKind:
        return self._unhealthy

    def create_task(self, workdir, title, permissions=None):
        return "ses_fake"

    def send_prompt(self, sid, prompt, workdir):
        pass

    def poll(self, sid, workdir):
        if len(self._polls) > 1:
            return self._polls.pop(0)
        return self._polls[0]

    def transcript(self, sid, workdir):
        return self._transcript

    def cancel(self, sid, workdir):
        self.cancelled = True


def _run(monkeypatch, polls, timeout=1, transcript=None):
    fake = _FakeBackend(polls, transcript=transcript)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    # time.time() steuert die Loop-Dauer: die ersten zwei Aufrufe (t0 + erste
    # While-Prüfung) liefern 0 → Loop startet; danach 1000 → sofort Timeout.
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hallo",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": timeout,
    }
    res = agent_step._step_agent(ctx, step, lambda m: None)
    return res, fake


def test_agent_timeout_summary_includes_last_text_and_tools(monkeypatch):
    running = {
        "status": "running",
        "text": "ich arbeite gerade an der PR …",
        "tokens": {"input": 10, "output": 2},
        "cost": 0.0,
        "tools": ["shell", "read"],
    }
    res, fake = _run(monkeypatch, [running])
    assert res["ok"] is False
    assert "timeout" in res["summary"]
    assert "ses_fake" in res["summary"]
    # Diagnose: last text + tools are in the summary.
    assert "last text: ich arbeite gerade an der PR" in res["summary"]
    assert "Tools: shell, read" in res["summary"]
    assert fake.cancelled is True


def test_agent_timeout_without_text_or_tools_is_plain(monkeypatch):
    running = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    res, _ = _run(monkeypatch, [running])
    assert res["ok"] is False
    assert "timeout" in res["summary"]
    assert "last text" not in res["summary"]
    assert "Tools:" not in res["summary"]


def test_agent_timeout_flushes_partial_output_to_run_log(monkeypatch):
    """#427/ADR 0081: on timeout the partial buffer (stdout tail, idle/byte counts)
    is flushed into the run log instead of discarded; with 1000s idle past the
    900s window and no recent byte the timeout classifies `transient` (ADR 0035)."""
    emits: list[str] = []

    class _TimeoutCli(agent_step.OneShotCliBackend):
        name = "fakecli"

        def health(self):
            return True

        def diagnose(self):
            return None

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def partial_output(self, sid):
            return {
                "stdout_tail": "event before the hang",
                "stderr_tail": "",
                "idle_s": 1000.0,
                "output_bytes": 1234,
            }

    fake = _TimeoutCli()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hallo",
        "model": "m",
        "timeout": 900,
        "stale_after": 900,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    joined = "\n".join(emits)
    assert res["ok"] is False and res["failure_kind"] == "transient"
    assert "partial output 1234 bytes (idle 1000s)" in res["summary"]
    # The record (`output`) carries the partial tail *and* the liveness counts (#466);
    # no typed evidence fields (those stay with #472).
    assert res["output"].startswith("event before the hang")
    assert "partial output: 1234 bytes, idle 1000s" in res["output"]
    assert "pod_diagnostics" not in res and "idle_s" not in res and "output_bytes" not in res
    assert "agent stdout (end):" in joined and "event before the hang" in joined
    assert "agent partial output: 1234 bytes, idle 1000s at timeout" in joined


def _timeout_cli(monkeypatch, *, stale_opt_out=False):
    """Fake one-shot CLI that hangs silently; returns (emits, run-result) after forcing a timeout."""
    emits: list[str] = []

    class _SilentCli(agent_step.OneShotCliBackend):
        name = "fakecli"

        def health(self):
            return True

        def diagnose(self):
            return None

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def _stale_after(self):
            return None if stale_opt_out else super()._stale_after()

        def partial_output(self, sid):
            # The #427 signature: the CLI never printed a byte, then went idle.
            return {"stdout_tail": "", "stderr_tail": "", "idle_s": 1000.0, "output_bytes": 0}

    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: _SilentCli())
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",  # known name; create_backend is patched to the fake above
        "prompt": "hallo",
        "model": "m",
        "timeout": 900,
        "stale_after": 900,
    }
    return agent_step._step_agent(ctx, step, emits.append), emits


def test_agent_silent_timeout_emits_zero_byte_liveness(monkeypatch):
    """A completely silent (0-byte) hang still leaves liveness evidence in log, summary
    and the record `output` — the absence of output is itself the evidence (#427) —
    and classifies `transient` (ADR 0035: no progress until the end); typed liveness
    fields stay with #472."""
    res, emits = _timeout_cli(monkeypatch)
    joined = "\n".join(emits)
    assert res["ok"] is False and res["failure_kind"] == "transient"
    assert "agent partial output: 0 bytes, idle 1000s at timeout" in joined
    assert "partial output 0 bytes (idle 1000s)" in res["summary"]
    assert "partial output: 0 bytes, idle 1000s" in res["output"]
    assert "idle_s" not in res and "output_bytes" not in res


def test_agent_silent_timeout_respects_staleness_opt_out(monkeypatch):
    """A backend that opts out of staleness in `poll` (`_stale_after() is None`, step
    `stale_after: 0`) is not restarted early, but at the step timeout its byte evidence
    still classifies per ADR 0035 — silent the whole run is `transient`, and the
    liveness is flushed to the run log (ADR 0081)."""
    res, emits = _timeout_cli(monkeypatch, stale_opt_out=True)
    assert res["ok"] is False and res["failure_kind"] == "transient"
    assert "agent partial output: 0 bytes, idle 1000s at timeout" in "\n".join(emits)
    assert "partial output 0 bytes (idle 1000s)" in res["summary"]


def test_agent_step_stale_after_zero_reaches_backend(monkeypatch):
    """ADR 0081: a step's `stale_after: 0` is the explicit staleness opt-out and must
    reach the backend as 0 — not fall back to the env/default (900) as falsy."""
    seen: dict = {}
    fake = _FakeBackend([{"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}])

    def _create(backend_name, step, endpoint, model, stale_after):
        seen["stale_after"] = stale_after
        return fake

    monkeypatch.setattr(agent_step, "create_backend", _create)
    monkeypatch.delenv("FABRIKANT_AGENT_STALE_AFTER", raising=False)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hallo",
        "model": "m",
        "timeout": 900,
        "stale_after": 0,
    }
    res = agent_step._step_agent(ctx, step, lambda m: None)
    assert seen["stale_after"] == 0
    assert res["ok"] is True


@pytest.mark.parametrize(("floor", "expected"), [(0, "transient"), (1800, "outcome")])
def test_agent_timeout_classification_uses_the_floored_window(monkeypatch, floor, expected):
    """A session that printed and then was silent for 1000 s hung by the step's 900 s window, but not
    for a backend whose silent-tool floor still allows that silence."""

    class _SilentCli(agent_step.OneShotCliBackend):
        name = "fakecli"
        _stale_after_min = floor

        def health(self):
            return True

        def diagnose(self):
            return None

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def partial_output(self, sid):
            return {"stdout_tail": "tick", "stderr_tail": "", "idle_s": 1000.0, "output_bytes": 4}

    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: _SilentCli())
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1200.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {"name": "agent", "backend": "claude_code", "prompt": "hallo", "model": "m", "timeout": 1100}
    res = agent_step._step_agent(ctx, step, lambda m: None)
    assert res["failure_kind"] == expected


def test_agent_timeout_still_printing_is_outcome(monkeypatch):
    """ADR 0035/0081: bytes still flowing at the timeout means the agent was working —
    `outcome` (does not fit the time budget), not `transient`/`unknown`."""
    emits: list[str] = []

    class _WorkingCli(agent_step.OneShotCliBackend):
        name = "fakecli"

        def health(self):
            return True

        def diagnose(self):
            return None

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def partial_output(self, sid):
            return {"stdout_tail": "tick", "stderr_tail": "", "idle_s": 1.0, "output_bytes": 9999}

    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: _WorkingCli())
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hallo",
        "model": "m",
        "timeout": 900,
        "stale_after": 900,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    assert res["ok"] is False and res["failure_kind"] == "outcome"


def test_agent_timeout_stale_after_zero_observable_still_working_is_outcome(monkeypatch):
    """ADR 0035 no. 2: `stale_after: 0` (staleness opt-out) must not reach
    `_Progress.timeout_kind` verbatim for an observable backend — `min(0, elapsed) == 0`
    would classify every timeout `transient`, even one that progressed right up to it.
    The window falls back to the whole run instead."""
    running = {"status": "running", "text": "ich arbeite", "tokens": {}, "cost": 0.0, "tools": ["shell"]}
    fake = _FakeBackend([running])  # observable: NOT a OneShotCliBackend
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hallo",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 900,
        "stale_after": 0,
    }
    res = agent_step._step_agent(ctx, step, lambda m: None)
    assert res["ok"] is False and res["failure_kind"] == "outcome"


def test_agent_timeout_flushes_execution_diagnostics(monkeypatch):
    """Pod diagnostics captured before the discard (OOMKilled/restart/log, ADR 0081)
    reach the run log *and* the record `output` on timeout (#466); no typed field (#472)."""
    emits: list[str] = []

    class _DiagCli(agent_step.OneShotCliBackend):
        name = "fakecli"

        def health(self):
            return True

        def diagnose(self):
            return None

        def send_prompt(self, sid, prompt, workdir):
            pass

        def poll(self, sid, workdir):
            return {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}

        def partial_output(self, sid):
            return {
                "stdout_tail": "",
                "stderr_tail": "",
                "idle_s": 1000.0,
                "output_bytes": 0,
                "execution_diagnostics": "fab-exec-x:\nphase=Failed\nsandbox: restartCount=1; state.terminated reason=OOMKilled exitCode=137",
            }

    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: _DiagCli())
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "claude_code",
        "prompt": "hallo",
        "model": "m",
        "timeout": 900,
        "stale_after": 900,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    joined = "\n".join(emits)
    assert res["ok"] is False and res["failure_kind"] == "transient"
    assert "agent execution diagnostics:" in joined
    assert "OOMKilled" in joined and "restartCount=1" in joined
    # … and the record itself can say the pod was OOMKilled/restarted, without the log.
    assert "execution_diagnostics" not in res and "OOMKilled" in res["output"] and "restartCount=1" in res["output"]
    assert "partial output: 0 bytes, idle 1000s" in res["output"]


def test_agent_done_returns_output_and_usage(monkeypatch):
    done = {
        "status": "done",
        "text": "fertig",
        "tokens": {"input": 5, "output": 3},
        "cost": 0.01,
        "tools": ["bash"],
    }
    res, _ = _run(monkeypatch, [done])
    assert res["ok"] is True
    assert res["output"] == "fertig"
    assert res["agent_session"] == "ses_fake"
    assert res["usage"]["total_tokens"] == 8
    assert res["usage"]["cost_usd"] == 0.01


def test_agent_failed_returns_error_text(monkeypatch):
    failed = {"status": "failed", "text": "LLM 500", "tokens": {}, "cost": 0, "tools": []}
    res, fake = _run(monkeypatch, [failed])
    assert res["ok"] is False
    assert "LLM 500" in res["summary"]
    assert fake.cancelled is True


def test_agent_summary_shows_model_calls_and_logs_step_finishes(monkeypatch):
    """Model calls next to the tokens (the summed prompt tokens double-count the cache), and per
    model call a `step_finish` event with its context tokens in the session log."""
    done = {
        "status": "done",
        "text": "fertig",
        "tokens": {"input": 900, "output": 3},
        "cost": 0.0,
        "tools": [],
        "model_calls": 2,
        "step_finishes": [{"tokens": {"input": 100, "output": 1}}, {"tokens": {"input": 800, "cache_read": 790}}],
    }
    fake = _FakeBackend([done])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    events: list[tuple] = []

    class _Log:
        def event(self, kind, **data):
            events.append((kind, data))

    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd", "log": _Log()}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hallo",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 1,
    }
    res = agent_step._step_agent(ctx, step, lambda m: None)
    assert res["ok"] is True
    assert "2 model calls" in res["summary"]
    finishes = [d for k, d in events if k == "step_finish"]
    assert [f["call"] for f in finishes] == [1, 2]
    assert finishes[0]["tokens"] == {"input": 100, "output": 1}
    assert finishes[1]["tokens"] == {"input": 800, "cache_read": 790}


# ---------------------------------------------------------------- Health-Gate
def _run_unhealthy(monkeypatch, diagnose):
    fake = _FakeBackend(
        [{"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}],
        healthy=False,
        diagnosis=diagnose,
        unhealthy=FailureKind.TRANSIENT,
    )
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hallo",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 10,
    }
    return agent_step._step_agent(ctx, step, lambda m: None)


def test_agent_health_gate_reports_backend_diagnose(monkeypatch):
    # Regression (Port-Mismatch 2026-10-18): unhealthy-Backend muss die Ursache
    # nennen (diagnose()), nicht nur "unhealthy: <endpoint>".
    res = _run_unhealthy(monkeypatch, "opencode serve nicht erreichbar: http://e (Default-Port 4096)")
    assert res["ok"] is False
    assert res["summary"] == "opencode serve nicht erreichbar: http://e (Default-Port 4096)"


def test_agent_health_gate_fallback_without_diagnose(monkeypatch):
    res = _run_unhealthy(monkeypatch, None)
    assert res["ok"] is False
    assert res["summary"] == "opencode unhealthy: http://e"


# ---------------------------------------------------------------- Retry (transiente Fehler)
class _RetryFakeBackend:
    """Backend-Fake für Retry-Tests: `create_task` zählt die Versuche, `poll`
    liefert pro Versuch die nächste Status-Folge aus `sequences`."""

    def __init__(self, sequences):
        self._sequences = [list(s) for s in sequences]
        self.attempt = 0
        self.cancelled = 0

    def health(self):
        return True

    def diagnose(self):
        return None

    def create_task(self, workdir, title, permissions=None):
        self.attempt += 1
        return f"ses_{self.attempt}"

    def send_prompt(self, sid, prompt, workdir):
        pass

    def poll(self, sid, workdir):
        seq = self._sequences[self.attempt - 1]
        if len(seq) > 1:
            return seq.pop(0)
        return seq[0]

    def transcript(self, sid, workdir):
        return []

    def cancel(self, sid, workdir):
        self.cancelled += 1


def _run_retry(monkeypatch, fake, step_extra=None, workdir="/tmp/wd"):
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)  # kein Timeout
    ctx = {"project": "p", "run_id": "r1", "workdir": workdir}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hallo",
        "endpoint": "http://e",
        "model": "m",
        "timeout": 100,
    }
    step.update(step_extra or {})
    emits: list[str] = []
    res = agent_step._step_agent(ctx, step, emits.append)
    return res, fake, emits


def test_agent_retries_transient_failure_then_succeeds(monkeypatch):
    """Transienter Fehler (retryable) → Session wird neu gestartet, 2. Versuch
    erfolgreich → Run passt (statt den Run beim ersten API-Ausfall zu killen)."""
    failed = {"status": "failed", "retryable": True, "text": "API-Ausfall", "tokens": {}, "cost": 0, "tools": []}
    done = {"status": "done", "text": "fertig", "tokens": {"input": 5, "output": 3}, "cost": 0.0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is True
    assert res["output"] == "fertig"
    assert fake.attempt == 2  # 2 Versuche
    assert "Retry" in "\n".join(emits)


def test_agent_stale_retry_flushes_evidence_before_restart(monkeypatch):
    """#427: a stale session the retry heals still leaves its partial output and
    liveness line in the run log — the retry branch must not drop what `poll` collected."""
    failed = {
        "status": "failed",
        "retryable": True,
        "text": "hang inactive",
        "stdout_tail": "last event before the stall",
        "stderr_tail": "",
        "idle_s": 901.0,
        "output_bytes": 0,
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    done = {"status": "done", "text": "fertig", "tokens": {"input": 5, "output": 3}, "cost": 0.0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is True and fake.attempt == 2
    joined = "\n".join(emits)
    assert "last event before the stall" in joined
    assert "agent partial output: 0 bytes, idle 901s" in joined
    # The evidence is flushed before the retry notice, not after the restart.
    evidence_line = next(i for i, line in enumerate(emits) if "last event before the stall" in line)
    retry_line = next(i for i, line in enumerate(emits) if "Retry" in line or "retry" in line.lower())
    assert evidence_line < retry_line


def test_agent_retries_exhausted_returns_failure(monkeypatch):
    """Alle Versuche transient fehlgeschlagen → nach max_retries Fehler (kein
    endloser Retry-Loop)."""
    failed = {"status": "failed", "retryable": True, "text": "API-Ausfall", "tokens": {}, "cost": 0, "tools": []}
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed]] * 3), {"retries": 2})
    assert res["ok"] is False
    assert "API-Ausfall" in res["summary"]
    assert fake.attempt == 3  # 1 + 2 Retries


def test_agent_non_retryable_failure_does_not_retry(monkeypatch):
    """Nicht-transienter Fehler (kein retryable-Flag) → sofort Fehler, kein
    Retry (z. B. Config-Fehler neu zu starten bringt nichts)."""
    failed = {"status": "failed", "text": "LLM 500", "tokens": {}, "cost": 0, "tools": []}
    done = {"status": "done", "text": "fertig", "tokens": {}, "cost": 0, "tools": []}
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is False
    assert "LLM 500" in res["summary"]
    assert fake.attempt == 1  # kein Retry


def test_agent_context_exhausted_is_not_retried(monkeypatch):
    """Context window full: even a `retryable` session is not restarted — the same prompt fails again."""
    failed = {"status": "failed", "retryable": True, "text": "Prompt is too long", "tokens": {}, "cost": 0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[failed]] * 3), {"retries": 2})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert fake.attempt == 1
    assert any("Kontextfenster erschöpft" in line for line in emits)


def test_agent_retries_prose_failure_then_succeeds(monkeypatch):
    """A session that failed only because the model ended with prose restarts (the worktree keeps
    the work) — like the pr_review verdict retry (#287), but here for the builder changes step."""
    prose = {
        "status": "failed",
        "text": "Added tests and docs. Not implemented: nothing.",
        "exit_code": 1,
        "model_output": "Added tests and docs. Not implemented: nothing.",
        "prose_failure": True,
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    done = {"status": "done", "text": "fertig", "tokens": {}, "cost": 0.0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[prose], [done]]))
    assert res["ok"] is True
    assert res["output"] == "fertig"
    assert fake.attempt == 2
    assert any("Prosa statt Ergebnis" in line for line in emits)


def test_agent_retries_text_classified_transient_stream_error(monkeypatch):
    """A truncated stream (no `retryable` flag, only the error text) is transient: restart the
    session instead of killing a run that did its work (#289/#290)."""
    failed = {
        "status": "failed",
        "text": "OpenAI Chat stream ended without finish_reason",
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    done = {"status": "done", "text": "fertig", "tokens": {}, "cost": 0.0, "tools": []}
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is True
    assert fake.attempt == 2
    assert any("transienter Fehler" in line for line in emits)


def test_agent_retry_keeps_the_failed_sessions_worktree_changes(monkeypatch, tmp_path):
    """The issue's core expectation: a restart continues the work instead of dropping it.
    The failed session's changes stay in the worktree, and the new session starts in the same one."""
    prose = {"status": "failed", "text": "Added tests and docs.", "prose_failure": True}
    done = {"status": "done", "text": "fertig", "tokens": {}, "cost": 0.0, "tools": []}
    partial = tmp_path / "partial.txt"

    class _WorktreeBackend(_RetryFakeBackend):
        def __init__(self):
            super().__init__([[prose], [done]])
            self.seen: list[tuple[str, bool]] = []

        def send_prompt(self, sid, prompt, workdir):
            self.seen.append((workdir, partial.exists()))

        def poll(self, sid, workdir):
            partial.write_text("work of the failed session")
            return super().poll(sid, workdir)

    fake = _WorktreeBackend()
    res, _, _ = _run_retry(monkeypatch, fake, workdir=str(tmp_path))
    assert res["ok"] is True
    assert fake.attempt == 2
    assert fake.seen == [(str(tmp_path), False), (str(tmp_path), True)]


def test_agent_prose_failure_retries_exhausted_reports_prose(monkeypatch):
    """Without retries the prose failure is reported as before: class `outcome`, prose in `output`."""
    prose = {"status": "failed", "text": "summary", "model_output": "summary", "prose_failure": True}
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[prose]]), {"retries": 0})
    assert res["ok"] is False
    assert res["failure_kind"] == "outcome"
    assert res["prose_failure"] is True
    assert res["output"] == "summary"
    assert fake.attempt == 1


def test_agent_prose_failure_with_exhausted_context_is_not_retried(monkeypatch):
    """Context exhaustion wins over a prose-only ending: the same prompt cannot heal it."""
    prose = {
        "status": "failed",
        "text": "I added the tests. Prompt is too long for the model.",
        "prose_failure": True,
    }
    res, fake, emits = _run_retry(monkeypatch, _RetryFakeBackend([[prose]] * 3), {"retries": 2})
    assert res["ok"] is False
    assert res["failure_kind"] == "outcome"
    assert fake.attempt == 1
    assert any("Kontextfenster erschöpft" in line for line in emits)


def test_agent_transient_stream_error_retries_exhausted_stays_transient(monkeypatch):
    """A truncated stream keeps its class `transient` after all restarts (run retry can pick it up)."""
    failed = {"status": "failed", "text": "OpenAI Chat stream ended without finish_reason"}
    res, fake, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed]] * 3), {"retries": 2})
    assert res["ok"] is False
    assert res["failure_kind"] == "transient"
    assert fake.attempt == 3


def test_restart_reason_prefers_prose_then_transient():
    """The restart-cause helper keeps the message choice deterministic (prose before transient)."""
    trans = agent_step.Failure(agent_step.FailureKind.TRANSIENT)
    outcome = agent_step.Failure(agent_step.FailureKind.OUTCOME)
    assert agent_step._restart_reason({"prose_failure": True, "retryable": True}, trans) == "prose"
    assert agent_step._restart_reason({"retryable": True}, outcome) == "transient"
    assert agent_step._restart_reason({}, trans) == "transient"
    assert agent_step._restart_reason({}, outcome) is None


# ---------------------------------------------------------------- Transport-Fehler (ADR 0012)
class _FlakyBackend:
    """Backend-Fake für Transport-Fehler-Tests: `poll()` liefert pro Aufruf den
    nächsten Eintrag aus `outcomes` — ein `dict` (Status) ODER eine `Exception`
    (wird geworfen, z. B. Connection-Refused). Letzter Eintrag wird wiederholt.
    Zählt Poll- und Cancel-Aufrufe."""

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.polls = 0
        self.cancelled = 0

    def health(self):
        return True

    def diagnose(self):
        return None

    def create_task(self, workdir, title, permissions=None):
        return "ses_flaky"

    def send_prompt(self, sid, prompt, workdir):
        pass

    def poll(self, sid, workdir):
        self.polls += 1
        out = self._outcomes[0] if len(self._outcomes) > 1 else self._outcomes[-1]
        if len(self._outcomes) > 1:
            self._outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    def transcript(self, sid, workdir):
        return []

    def cancel(self, sid, workdir):
        self.cancelled += 1


def _run_flaky(monkeypatch, fake, timeout=100, timed_out=False):
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    if timed_out:
        # Wie in _run: erste zwei time.time()-Aufrufe 0.0 (Loop startet),
        # danach 1000.0 → sofort Timeout.
        calls = {"n": 0}

        def _fake_time():
            calls["n"] += 1
            return 0.0 if calls["n"] <= 2 else 1000.0

        monkeypatch.setattr(agent_step.time, "time", _fake_time)
    else:
        monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)  # kein Timeout
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hallo",
        "endpoint": "http://e",
        "model": "m",
        "timeout": timeout,
    }
    emits: list[str] = []
    res = agent_step._step_agent(ctx, step, emits.append)
    return res, fake, emits


def test_agent_transient_transport_error_then_success(monkeypatch):
    """Transport-Fehler (poll() wirft) → Step pollt weiter (kein Run-Kill);
    nächster Poll erfolgreich → Step passt (ADR 0012)."""
    done = {"status": "done", "text": "fertig", "tokens": {"input": 5, "output": 3}, "cost": 0.0, "tools": []}
    res, fake, emits = _run_flaky(monkeypatch, _FlakyBackend([ConnectionRefusedError("conn refused"), done]))
    assert res["ok"] is True
    assert res["output"] == "fertig"
    assert fake.polls >= 2  # Fehler-Poll + Erfolgs-Poll
    assert "Backend-Fehler" in "\n".join(emits)
    assert fake.cancelled == 0  # kein Cancel bei transientem Fehler


def test_agent_persistent_transport_error_times_out(monkeypatch):
    """Anhaltender Transport-Fehler bis zum Step-Timeout → Fehler mit
    Backend-Ursache im Summary (statt nur 'timeout nach Xs')."""
    res, fake, _ = _run_flaky(
        monkeypatch,
        _FlakyBackend([ConnectionRefusedError("conn refused")]),
        timeout=1,
        timed_out=True,
    )
    assert res["ok"] is False
    assert "timeout" in res["summary"]
    assert "Backend-Fehler" in res["summary"]
    assert "conn refused" in res["summary"]
    assert fake.cancelled == 1  # Cancel erst beim Timeout


def test_agent_transport_error_does_not_cancel_prematurely(monkeypatch):
    """Mehrere Transport-Fehler in Folge → Session wird NICHT vorzeitig
    gecancelt (erst beim Timeout); Step erholt sich, wenn das Backend zurückkommt."""
    done = {"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}
    res, fake, _ = _run_flaky(
        monkeypatch,
        _FlakyBackend([ConnectionRefusedError("a"), ConnectionRefusedError("b"), done]),
    )
    assert res["ok"] is True
    assert fake.cancelled == 0
    assert fake.polls == 3


# ---------------------------------------------------------------- Konversations-Log
def _msg(finish, *parts):
    return {"info": {"role": "assistant", "finish": finish}, "parts": list(parts)}


def test_agent_conversation_written_to_log(monkeypatch):
    """Prompt (Input) + Assistant-Text + Tool-Calls (Konversation) landen im Run-Log.

    Die letzte, noch in Progress befindliche Message (finish=tool-calls) wird
    erst beim Flush (Session-Ende) emittiert — nicht zu früh halb fertig."""
    transcript = [
        _msg("stop", {"type": "text", "text": "Ich schaue mir den Code an."}),
        _msg(
            "tool-calls",
            {"type": "tool", "text": json.dumps({"name": "bash"}), "state": {"status": "completed"}},
        ),
        # letzte Message: in Progress → wird erst beim Flush emittiert
        _msg("tool-calls", {"type": "text", "text": "Fertig, ich habe den Bug gefixt."}),
    ]
    done = {
        "status": "done",
        "text": "Fertig, ich habe den Bug gefixt.",
        "tokens": {"input": 5, "output": 3},
        "cost": 0.0,
        "tools": ["bash"],
    }
    emits: list[str] = []
    fake = _FakeBackend([done], transcript=transcript)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)  # kein Timeout
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "Fixe den Bug in foo.py",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 100,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    assert res["ok"] is True
    joined = "\n".join(emits)
    # Input: Prompt im Log
    assert "agent prompt" in joined
    assert "Fixe den Bug in foo.py" in joined
    # Konversation: Assistant-Text + Tool-Call
    assert "agent sagt: Ich schaue mir den Code an." in joined
    assert "agent tool: bash [completed]" in joined
    # Output: Final-Text (war die in-Progress-Message, kommt per Flush)
    assert "agent sagt: Fertig, ich habe den Bug gefixt." in joined


def test_agent_prompt_is_capped_in_log(monkeypatch):
    """Sehr lange Prompts werden im Log gekappt (kein Log-Sprengen)."""
    long_prompt = "x" * 5000
    done = {"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}
    emits: list[str] = []
    fake = _FakeBackend([done])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_step.time, "time", lambda: 0.0)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": long_prompt,
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 100,
    }
    agent_step._step_agent(ctx, step, emits.append)
    joined = "\n".join(emits)
    assert "agent prompt (5000 characters):" in joined
    assert "truncated" in joined
    # The full prompt (5000 x) must not appear completely in the log.
    assert "x" * 2500 not in joined


def test_agent_in_progress_last_message_held_back_until_flush(monkeypatch):
    """Eine in-Progress-letzte Message (finish=tool-calls) wird NICHT im
    Live-Tick emittiert, sondern erst beim Flush — sonst halb fertig."""
    # Nur EINE Message, in Progress. poll() meldet "running" (kein done),
    # dann Timeout → Flush emittiert die Message.
    transcript = [_msg("tool-calls", {"type": "text", "text": "arbeite gerade …"})]
    running = {"status": "running", "text": "arbeite gerade …", "tokens": {}, "cost": 0, "tools": []}
    emits: list[str] = []
    fake = _FakeBackend([running], transcript=transcript)
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    # Wie in _run: erste zwei time.time()-Aufrufe 0.0 (Loop startet), dann 1000 → Timeout.
    calls = {"n": 0}

    def _fake_time():
        calls["n"] += 1
        return 0.0 if calls["n"] <= 2 else 1000.0

    monkeypatch.setattr(agent_step.time, "time", _fake_time)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {
        "name": "agent",
        "backend": "opencode",
        "prompt": "hallo",
        "endpoint": "http://e",
        "model": "ollama/m",
        "timeout": 1,
    }
    res = agent_step._step_agent(ctx, step, emits.append)
    assert res["ok"] is False  # timeout
    joined = "\n".join(emits)
    # Die in-Progress-Message wurde (per Flush) emittiert …
    assert "agent sagt: arbeite gerade …" in joined
    # … aber genau EINMAL (nicht im Live-Tick UND beim Flush).
    assert joined.count("agent sagt: arbeite gerade …") == 1


# ---------------------------------------------------------------- github_identity (ADR 0010)
class _FakeCli(agent_step.OneShotCliBackend):
    name = "fakecli"

    def health(self):
        return False  # Step endet nach dem Identity-Setup am Health-Gate

    def diagnose(self):
        return "stop"


def _identity_step(role):
    return {"name": "a", "backend": "claude_code", "model": "m", "prompt": "p", "github_identity": role}


def test_github_identity_sets_role_token_on_cli_backend(monkeypatch):
    fake = _FakeCli()
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "qa-token")
    res = agent_step._step_agent({"project": "p", "run_id": "r", "workdir": "/tmp"}, _identity_step("reviewer"), print)
    assert res["summary"] == "stop"
    assert fake.extra_env["GH_TOKEN"] == fake.extra_env["GITHUB_TOKEN"] == "qa-token"


def test_github_identity_missing_token_fails_step(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: _FakeCli())
    monkeypatch.delenv("GITHUB_REVIEWER_TOKEN", raising=False)
    monkeypatch.setenv("FABRIKANT_ENV_FILE", str(tmp_path / "none.env"))
    res = agent_step._step_agent({"project": "p", "run_id": "r", "workdir": "/tmp"}, _identity_step("reviewer"), print)
    assert res["ok"] is False and "GITHUB_REVIEWER_TOKEN" in res["summary"]


def test_github_identity_rejected_for_server_backend(monkeypatch):
    fake = _FakeBackend([{"status": "done"}])
    fake.name = "opencode"
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    step = {**_identity_step("dev"), "backend": "opencode", "endpoint": "http://e", "model": "o/m"}
    res = agent_step._step_agent({"project": "p", "run_id": "r", "workdir": "/tmp"}, step, print)
    assert res["ok"] is False and "nur für CLI-Backends" in res["summary"]


# ---------------------------------------------------------------- Fehlerklasse (ADR 0035)
def test_agent_timeout_while_working_is_outcome(monkeypatch):
    """Timeout, während der Agent noch Fortschritt zeigte → outcome (passt nicht ins Zeitbudget)."""
    working = {"status": "running", "text": "arbeite …", "tokens": {}, "cost": 0, "tools": ["bash"]}
    res, _ = _run(monkeypatch, [working])
    assert res["failure_kind"] == "outcome"


def test_agent_timeout_without_progress_is_transient(monkeypatch):
    """Session bis zuletzt ohne Fortschritt (hängende Session) → transient."""
    idle = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    res, _ = _run(monkeypatch, [idle])
    assert res["failure_kind"] == "transient"


def test_agent_timeout_with_backend_error_is_transient(monkeypatch):
    res, _, _ = _run_flaky(monkeypatch, _FlakyBackend([ConnectionRefusedError("x")]), timeout=1, timed_out=True)
    assert res["failure_kind"] == "transient"


def test_agent_failed_session_without_hint_uses_text_fallback(monkeypatch):
    failed = {"status": "failed", "text": "Error: 429 Too Many Requests", "tokens": {}, "cost": 0, "tools": []}
    res, _ = _run(monkeypatch, [failed])
    assert res["failure_kind"] == "transient"
    unknown = {"status": "failed", "text": "LLM lieferte Unsinn", "tokens": {}, "cost": 0, "tools": []}
    res, _ = _run(monkeypatch, [unknown])
    assert res["failure_kind"] == "unknown"


def test_agent_retries_exhausted_is_transient(monkeypatch):
    failed = {"status": "failed", "retryable": True, "text": "API-Ausfall", "tokens": {}, "cost": 0, "tools": []}
    res, _, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed]] * 3), {"retries": 2})
    assert res["failure_kind"] == "transient"


def test_agent_backend_reported_kind_wins(monkeypatch):
    reset = "2026-10-26T14:00:00+00:00"
    failed = {
        "status": "failed",
        "text": "Limit",
        "failure_kind": "transient",
        "retry_after": reset,
        "tokens": {},
        "cost": 0,
        "tools": [],
    }
    res, _ = _run(monkeypatch, [failed])
    assert (res["failure_kind"], res["retry_after"]) == ("transient", reset)


@pytest.mark.parametrize("kind", [FailureKind.TRANSIENT, FailureKind.ENVIRONMENT])
def test_agent_health_gate_uses_backend_kind(monkeypatch, kind):
    fake = _FakeBackend(
        [{"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}],
        healthy=False,
        diagnosis="weg",
        unhealthy=kind,
    )
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    step = {"name": "a", "backend": "opencode", "prompt": "p", "endpoint": "http://e", "model": "m"}
    res = agent_step._step_agent({"project": "p", "run_id": "r", "workdir": "/tmp"}, step, lambda m: None)
    assert res["failure_kind"] == kind.value


def test_agent_config_errors_are_environment(monkeypatch):
    ctx = {"project": "p", "run_id": "r", "workdir": "/tmp"}
    assert agent_step._step_agent(ctx, {"backend": "opencode"}, lambda m: None)["failure_kind"] == "environment"
    res = agent_step._step_agent(ctx, {"backend": "opencode", "prompt": "p"}, lambda m: None)
    assert res["failure_kind"] == "environment"  # endpoint/model fehlen
    with pytest.raises(ValueError):  # ConfigError bleibt ein ValueError
        agent_step._step_agent(ctx, {"backend": "gibtsnicht", "prompt": "p"}, lambda m: None)


def test_opencode_sandbox_mode_needs_no_endpoint(monkeypatch):
    """Sandbox (ADR 0054): Config aus der LLM-Verbindung — opencode braucht nur das Modell,
    kein endpoint (wird ignoriert). Ohne Sandbox bleibt das endpoint Pflicht."""
    fake = _FakeBackend([{"status": "done", "text": "ok", "tokens": {}, "cost": 0, "tools": []}])
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", lambda s: None)
    ctx = {"project": "p", "run_id": "r", "workdir": "/tmp"}
    step = {"name": "a", "backend": "opencode", "prompt": "p", "model": "lan/qwen"}
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    assert agent_step._step_agent(ctx, step, lambda m: None)["ok"] is True
    monkeypatch.setenv("FABRIKANT_SANDBOX", "0")
    res = agent_step._step_agent(ctx, step, lambda m: None)
    assert res["ok"] is False and "endpoint/model fehlen" in res["summary"]


def test_progress_one_shot_without_signal_is_unknown():
    p = agent_step._Progress(started=0.0)
    p.observe([], {"text": "", "tools": []})
    assert p.timeout_kind(now=5000.0, window=900, observable=False) is FailureKind.UNKNOWN
    assert p.timeout_kind(now=5000.0, window=900, observable=True) is FailureKind.TRANSIENT


def test_progress_no_signal_with_short_timeout_is_transient():
    """timeout < window: eine Session, die nie etwas geliefert hat, hängt — nicht „noch am Arbeiten“."""
    p = agent_step._Progress(started=0.0)
    p.observe([], {"text": "", "tools": []})
    assert p.timeout_kind(now=600.0, window=900, observable=True) is FailureKind.TRANSIENT


def test_progress_first_snapshot_is_baseline_not_progress():
    """Das Transcript enthält beim ersten Poll schon den gesendeten Prompt: das ist kein Fortschritt."""
    prompt = [{"info": {"role": "user"}, "parts": [{"type": "text", "text": "p"}]}]
    p = agent_step._Progress(started=0.0)
    for _ in range(3):  # Session antwortet nie
        p.observe(prompt, {"text": "", "tools": []})
    assert not p.seen_any
    assert p.timeout_kind(now=600.0, window=900, observable=True) is FailureKind.TRANSIENT
    p.observe([*prompt, {"info": {"role": "assistant"}, "parts": []}], {"text": "arbeite", "tools": []})
    assert p.seen_any


def test_progress_window_capped_by_runtime():
    p = agent_step._Progress(started=0.0)
    p.seen_any = True
    p.last_change = 0.0  # Fortschritt nur ganz am Anfang, dann 600 s Stille bei timeout 600 < window
    assert p.timeout_kind(now=600.0, window=900, observable=True) is FailureKind.TRANSIENT
    p.last_change = 550.0  # kurz vor dem Timeout noch gearbeitet
    assert p.timeout_kind(now=600.0, window=900, observable=True) is FailureKind.OUTCOME


def test_agent_timeout_reports_usage(monkeypatch):
    """Auch ein Timeout hat Tokens/Kosten verbraucht — sie landen im Step-Result."""
    running = {"status": "running", "text": "x", "tokens": {"input": 100, "output": 20}, "cost": 0.5, "tools": []}
    res, _ = _run(monkeypatch, [running])
    assert res["ok"] is False
    assert res["usage"]["prompt_tokens"] == 100
    assert res["usage"]["completion_tokens"] == 20
    assert res["usage"]["total_tokens"] == 120
    assert res["usage"]["cost_usd"] == 0.5


def test_agent_failed_reports_usage(monkeypatch):
    failed = {"status": "failed", "text": "LLM 500", "tokens": {"input": 7, "output": 1}, "cost": 0.1, "tools": []}
    res, _, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed]]))
    assert res["ok"] is False
    assert res["usage"]["total_tokens"] == 8


def test_agent_retry_accumulates_usage_of_discarded_attempts(monkeypatch):
    """Verbrauch eines fehlgeschlagenen, neu gestarteten Versuchs geht nicht verloren."""
    failed = {"status": "failed", "retryable": True, "text": "x", "tokens": {"input": 10, "output": 2}, "cost": 0.2}
    done = {"status": "done", "text": "ok", "tokens": {"input": 5, "output": 3}, "cost": 0.3, "tools": []}
    res, _, _ = _run_retry(monkeypatch, _RetryFakeBackend([[failed], [done]]))
    assert res["ok"] is True
    assert res["usage"]["prompt_tokens"] == 15
    assert res["usage"]["completion_tokens"] == 5
    assert res["usage"]["cost_usd"] == pytest.approx(0.5)


def test_session_failed_reports_exit_and_stderr_tail(monkeypatch):
    """Abgestürzte One-Shot-CLI: Exit-Code mit Signalname in der Summary, das stderr-Ende redigiert
    als `output` und im Run-Log — dort steht die Ursache, nicht im gekürzten `text`."""
    planted = "super-secret-value-123"
    monkeypatch.setattr(secrets, "_env_secrets", [planted])
    lines: list[str] = []
    last = {
        "status": "failed",
        "text": "=" * 60 + "\nBun v1.4.4",
        "exit_code": 134,
        "stderr_tail": f"token {planted}\npanic(main thread): Segmentation fault at address 0x10",
    }
    res = agent_step._session_failed(last, "claude_code-abc", {"model": "m"}, lines.append)
    assert res["ok"] is False
    assert "(exit 134 (SIGABRT))" in res["summary"]
    assert res["exit_code"] == 134
    assert res["output"].endswith("Segmentation fault at address 0x10")
    assert planted not in res["output"] and "[REDACTED]" in res["output"]
    assert "    panic(main thread): Segmentation fault at address 0x10" in lines
    assert not any(planted in line for line in lines)


def test_session_failed_without_exit_info_keeps_old_shape():
    """Backends ohne Exit-Infos (opencode serve): Summary wie bisher, kein output/exit_code."""
    lines: list[str] = []
    res = agent_step._session_failed({"status": "failed", "text": "boom"}, "s1", {}, lines.append)
    assert res["summary"] == "agent session failed: boom (session s1)"
    assert "exit_code" not in res and "output" not in res
    assert lines == []


def test_session_failed_emits_stdout_tail():
    """#427/ADR 0081/#466: a stale/failed one-shot session's partial stdout/stderr and
    liveness reach the run log; stderr stays the preferred base of the record `output`,
    with the liveness counts and pod diagnostics appended (no typed fields, #472)."""
    lines: list[str] = []
    last = {
        "status": "failed",
        "retryable": True,
        "text": "hang inactive",
        "stdout_tail": "last JSONL event before the hang",
        "stderr_tail": "panic at the end",
        "idle_s": 901.0,
        "output_bytes": 42,
        "execution_diagnostics": "fab-exec-x:\nphase=Failed\nsandbox: restartCount=0; state.terminated reason=OOMKilled exitCode=137",
    }
    res = agent_step._session_failed(last, "opencode-abc", {"model": "m"}, lines.append)
    joined = "\n".join(lines)
    assert "agent stdout (end):" in joined and "last JSONL event before the hang" in joined
    assert "agent stderr (end):" in joined and "panic at the end" in joined
    assert "agent partial output: 42 bytes, idle 901s" in joined
    assert "agent execution diagnostics:" in joined and "OOMKilled" in joined and "restartCount=0" in joined
    assert res["output"].startswith("panic at the end")  # stderr preferred base of `output`
    assert "partial output: 42 bytes, idle 901s" in res["output"]
    assert "execution_diagnostics:" in res["output"] and "OOMKilled" in res["output"]
    assert res["failure_kind"] == "transient"  # retryable stale session
    # Evidence rides the record `output` text; no typed evidence fields (#472).
    assert "pod_diagnostics" not in res and "execution_diagnostics" not in res
    assert "idle_s" not in res and "output_bytes" not in res


def test_session_failed_stdout_only_becomes_output_without_stderr():
    """No stderr: the flushed stdout tail is the evidence that lands in `output`."""
    lines: list[str] = []
    last = {"status": "failed", "text": "boom", "stdout_tail": "only-stdout-evidence"}
    res = agent_step._session_failed(last, "s1", {}, lines.append)
    assert res["output"] == "only-stdout-evidence"
    assert any("only-stdout-evidence" in line for line in lines)


def test_session_failed_prose_failure_prefers_model_output_over_stdout_tail():
    """A real opencode_cli prose failure carries `stdout_tail` (raw JSONL events,
    attached by `poll`). The record `output` must still start with the extracted
    model prose — pr_review's verdict salvage parses it from there and cannot parse
    concatenated JSONL — while the JSONL tail still reaches the run log."""
    from fabrikant.steps.review import _parse_verdict

    lines: list[str] = []
    prose = '{"verdict": "approved", "findings": [], "summary": "looks good"}'
    jsonl_tail = json.dumps({"type": "text", "part": {"type": "text", "text": prose}})
    last = {
        "status": "failed",
        "text": prose,
        "exit_code": 1,
        "stderr_tail": "",
        "stdout_tail": jsonl_tail,
        "idle_s": 1.0,
        "output_bytes": 123,
        "model_output": prose,
        "prose_failure": True,
    }
    res = agent_step._session_failed(last, "opencode-abc", {}, lines.append)
    assert res["prose_failure"] is True
    assert res["output"].startswith(prose)
    assert _parse_verdict(res["output"]) is not None  # verdict salvage survives the stdout tail
    assert any(jsonl_tail in line for line in lines)  # … but the JSONL still reaches the run log


def test_session_failed_truncated_text_is_marked_and_starts_at_a_word():
    """A text longer than the failure budget is cut with a leading ellipsis that
    starts at a word boundary — the summary must not begin mid-word (observed:
    '…rs, message keys, and a changelog entry')."""
    text = "x" * 20 + " " + "word " * 100 + "final tail sentence"
    res = agent_step._session_failed({"status": "failed", "text": text}, "s1", {}, lambda _lines: None)
    assert res["summary"].startswith("agent session failed: …")
    frag = res["summary"].split(": ", 1)[1].removesuffix(" (session s1)")
    first_word = frag[1:].split(" ")[0]
    assert first_word == "word"  # snapped to a word boundary, no mid-word fragment
    assert frag.endswith("final tail sentence")
    assert len(frag) <= agent_step._FAILURE_TEXT_CHARS


def test_failure_tail_keeps_a_text_within_the_budget_whole():
    text = "a" * agent_step._FAILURE_TEXT_CHARS
    assert agent_step._failure_tail(text) == text  # no ellipsis, no lost character


def test_failure_tail_without_a_nearby_space_cuts_mid_word():
    """A word boundary that would drop most of the budget is ignored; the cut stays marked."""
    tail = agent_step._failure_tail("x" * 500 + " end", budget=50)
    assert tail.startswith("…x") and tail.endswith(" end") and len(tail) == 50


def test_session_failed_context_exhausted_warns_as_outcome():
    """Context window full: warning in the log, class `outcome` (no retry)."""
    lines: list[str] = []
    last = {"status": "failed", "text": "API Error: 400 Prompt is too long", "stderr_tail": ""}
    res = agent_step._session_failed(last, "s1", {}, lines.append)
    assert res["failure_kind"] == "outcome"
    assert any("Kontextfenster erschöpft (session s1)" in line for line in lines)


def test_session_failed_context_phrase_in_echoed_prompt_is_not_exhaustion():
    """Regression: codex echoes the prompt to stderr — a prompt mentioning the context window must not
    turn an auth error into `outcome`; the stderr tail stays in the log/record."""
    lines: list[str] = []
    tail = "user\nKeep the change small, the context window is full of old notes.\nERROR: 401 Unauthorized"
    last = {"status": "failed", "text": "401 Unauthorized", "exit_code": 1, "stderr_tail": tail}
    res = agent_step._session_failed(last, "s1", {}, lines.append)
    assert res["failure_kind"] != "outcome"
    assert not any("Kontextfenster" in line for line in lines)
    assert "context window is full" in res["output"]


def test_session_failed_other_errors_do_not_warn_about_context():
    lines: list[str] = []
    res = agent_step._session_failed({"status": "failed", "text": "boom"}, "s1", {}, lines.append)
    assert res["failure_kind"] == "unknown"
    assert not any("Kontextfenster" in line for line in lines)


def test_session_failed_prose_failure_is_outcome_with_end_of_output():
    """Exit ≠ 0 without an error event, but the model delivered prose: class `outcome` (not
    `unknown` — the agent step restarts it, pr_review can retry the verdict), the prose end goes
    into `output`, and the failure text is cut ONCE, at the end (no mid-word fragment from a
    double cut)."""
    lines: list[str] = []
    prose = "A" * 400 + "\nthe review concludes the PR looks good"
    last = {
        "status": "failed",
        "text": prose,
        "exit_code": 1,
        "stderr_tail": "",
        "model_output": prose,
        "prose_failure": True,
    }
    res = agent_step._session_failed(last, "opencode-abc", {}, lines.append)
    assert res["failure_kind"] == "outcome"
    assert res["prose_failure"] is True
    assert res["output"].endswith("the review concludes the PR looks good")
    assert "the review concludes the PR looks good" in res["summary"]
    body = res["summary"].split(": ", 1)[1].rsplit(" (session", 1)[0]
    assert len(body) <= 300 and body.endswith("the review concludes the PR looks good")


@pytest.mark.parametrize("running_polls", [1, 7])
def test_agent_poll_interval_backs_off_to_the_maximum(monkeypatch, running_polls):
    """A quick session ends the step after one short pause; a long one doubles up to the maximum."""
    running = {"status": "running", "text": "", "tokens": {}, "cost": 0, "tools": []}
    done = {**running, "status": "done", "text": "ok"}
    fake = _FakeBackend([running] * running_polls + [done])
    sleeps: list[float] = []
    monkeypatch.setattr(agent_step, "create_backend", lambda *a, **k: fake)
    monkeypatch.setattr(agent_step.time, "sleep", sleeps.append)
    ctx = {"project": "p", "run_id": "r1", "workdir": "/tmp/wd"}
    step = {"name": "agent", "backend": "claude_code", "prompt": "hallo", "model": "m"}
    assert agent_step._step_agent(ctx, step, lambda m: None)["ok"] is True
    low, high = agent_step._POLL_INTERVAL_MIN_S, agent_step._POLL_INTERVAL_MAX_S
    assert sleeps == [min(high, low * 2**n) for n in range(running_polls)]
    assert running_polls == 1 or sleeps[-1] == high


def test_agent_live_metrics_tokens_tools_ttft_and_session_gauge(monkeypatch):
    """ADR 0088: cumulative poll values become token deltas; tools/TTFT counted live."""
    from fabrikant import metrics
    from fabrikant.tokens import TokenCounts

    state = {"tokens": TokenCounts(), "tools_n": 0, "ttft": False}
    backend = "metricstestbackend"
    assert metrics.FABRIKANT_AGENT_TOKENS_TOTAL.value(backend=backend, direction="input") == 0.0
    agent_step._observe_live_backend_metrics(
        backend,
        {"tokens": {"input": 10, "output": 0}, "tools": [], "text": ""},
        state,
        100.0,
    )
    assert state["ttft"] is False
    assert metrics.FABRIKANT_AGENT_TOKENS_TOTAL.value(backend=backend, direction="input") == 10.0
    agent_step._observe_live_backend_metrics(
        backend,
        {"tokens": {"input": 25, "output": 4}, "tools": ["Read File!", {"name": "shell"}], "text": "hi"},
        state,
        100.0,
    )
    # Cumulative values: only the delta (15 in / 4 out) counts, not the totals again.
    assert metrics.FABRIKANT_AGENT_TOKENS_TOTAL.value(backend=backend, direction="input") == 25.0
    assert metrics.FABRIKANT_AGENT_TOKENS_TOTAL.value(backend=backend, direction="output") == 4.0
    assert metrics.FABRIKANT_AGENT_TOOL_CALLS_TOTAL.value(backend=backend, tool="read_file_") == 1.0
    assert metrics.FABRIKANT_AGENT_TOOL_CALLS_TOTAL.value(backend=backend, tool="shell") == 1.0
    assert metrics.FABRIKANT_AGENT_TIME_TO_FIRST_TOKEN_SECONDS.count(backend=backend) == 1.0
    # A later poll with a shorter tools list and repeated totals counts nothing new.
    agent_step._observe_live_backend_metrics(
        backend,
        {"tokens": {"input": 25, "output": 4}, "tools": ["Read File!"], "text": "more"},
        state,
        100.0,
    )
    assert metrics.FABRIKANT_AGENT_TOKENS_TOTAL.value(backend=backend, direction="input") == 25.0
    assert metrics.FABRIKANT_AGENT_TOOL_CALLS_TOTAL.value(backend=backend, tool="read_file_") == 1.0
    assert metrics.FABRIKANT_AGENT_TIME_TO_FIRST_TOKEN_SECONDS.count(backend=backend) == 1.0
    # Non-list tools are ignored rather than crashing the poll loop.
    agent_step._observe_live_backend_metrics(backend, {"tokens": {}, "tools": "shell", "text": ""}, state, 100.0)


def test_tool_label_sanitizes_and_bounds():
    assert agent_step._tool_label("Read") == "read"
    assert agent_step._tool_label("a b/c") == "a_b_c"
    assert agent_step._tool_label({"tool": "Shell"}) == "shell"
    assert agent_step._tool_label({"name": ""}) == "unknown"
    assert agent_step._tool_label(None) == "unknown"
    assert agent_step._tool_label(42) == "unknown"
    assert len(agent_step._tool_label("x" * 100)) == 64


def test_agent_timeout_path_updates_session_metrics(monkeypatch):
    from fabrikant import metrics

    before_active = metrics.FABRIKANT_AGENT_SESSIONS_ACTIVE.value(backend="opencode")
    before_attempts = metrics.FABRIKANT_AGENT_ATTEMPTS_TOTAL.value(backend="opencode", outcome="timeout")
    running = {
        "status": "running",
        "text": "working",
        "tokens": {"input": 10, "output": 2},
        "cost": 0.0,
        "tools": ["shell"],
    }
    res, _fake = _run(monkeypatch, [running])
    assert res["ok"] is False
    # Gauge returned to its previous value, the attempt was counted exactly once.
    assert metrics.FABRIKANT_AGENT_SESSIONS_ACTIVE.value(backend="opencode") == before_active
    assert metrics.FABRIKANT_AGENT_ATTEMPTS_TOTAL.value(backend="opencode", outcome="timeout") == before_attempts + 1
    assert metrics.FABRIKANT_AGENT_TOOL_CALLS_TOTAL.value(backend="opencode", tool="shell") >= 1.0


def test_ttft_not_recorded_from_terminal_poll_but_tokens_and_tools_are():
    """First text/tool/output only on the terminal poll: `now - t0` would be the
    whole session duration, not TTFT (ADR 0088) — tokens/tools still count."""
    from fabrikant import metrics
    from fabrikant.tokens import TokenCounts

    backend = "metricstermbackend"
    state = {"tokens": TokenCounts(), "tools_n": 0, "ttft": False}
    before_ttft = metrics.FABRIKANT_AGENT_TIME_TO_FIRST_TOKEN_SECONDS.count(backend=backend)
    agent_step._observe_live_backend_metrics(
        backend,
        {
            "status": "done",
            "tokens": {"input": 7, "output": 2},
            "tools": ["shell"],
            "text": "final",
        },
        state,
        100.0,
    )
    assert metrics.FABRIKANT_AGENT_TIME_TO_FIRST_TOKEN_SECONDS.count(backend=backend) == before_ttft
    assert metrics.FABRIKANT_AGENT_TOKENS_TOTAL.value(backend=backend, direction="input") == 7.0
    assert metrics.FABRIKANT_AGENT_TOKENS_TOTAL.value(backend=backend, direction="output") == 2.0
    assert metrics.FABRIKANT_AGENT_TOOL_CALLS_TOTAL.value(backend=backend, tool="shell") == 1.0
    # The same first output on a running poll does record TTFT.
    backend2 = "metricsrunbackend"
    state2 = {"tokens": TokenCounts(), "tools_n": 0, "ttft": False}
    before2 = metrics.FABRIKANT_AGENT_TIME_TO_FIRST_TOKEN_SECONDS.count(backend=backend2)
    agent_step._observe_live_backend_metrics(
        backend2, {"status": "running", "tokens": {"input": 0, "output": 0}, "tools": [], "text": "hi"}, state2, 100.0
    )
    assert metrics.FABRIKANT_AGENT_TIME_TO_FIRST_TOKEN_SECONDS.count(backend=backend2) == before2 + 1.0
