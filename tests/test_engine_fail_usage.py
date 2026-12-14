"""Engine: the token usage and cost of a failed step land in the session log.

A failed step (``ok: False``) carries its usage in its ``step_done`` event, so the
cost of a failure is not lost (costs.py sums the step_done events)."""

from __future__ import annotations

import json

from fabrikant import engine, sessionlog
from fabrikant.engine import run_loop

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).

USAGE = {"prompt_tokens": 3, "completion_tokens": 4, "cost_usd": 0.5}


def _write_spec(projects_dir, tmp_path, name):
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        f"name: {name}\nroot: {root}\nloops:\n  s:\n    steps:\n"
        "    - name: broken\n      type: agent\n      prompt: x\n"
    )
    return root


def test_failed_step_usage_lands_in_step_done_event(runs_dir, projects_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(
        engine,
        "_dispatch_step",
        lambda ctx, step, emit: {
            "ok": False,
            "summary": "kaputt",
            "usage": USAGE,
            "failure_kind": "outcome",
        },
    )
    _write_spec(projects_dir, tmp_path, "fail_usage")
    rec = run_loop("fail_usage", "s")
    assert rec["status"] == "fail"
    assert rec["steps"][0]["status"] == "fail"
    # Das Step-Record behält das Usage ebenfalls (Tracing-Baustein).
    assert rec["steps"][0]["usage"] == USAGE

    # Das step_done-Event des fehlgeschlagenen Steps trägt das Usage.
    [event] = [
        e
        for e in sessionlog.session_log_dump(rec["id"])["events"]
        if e["kind"] == "step_done" and e["step_name"] == "broken"
    ]
    assert json.loads(event["data"])["usage"] == USAGE
