"""Guard: everything a step puts into its run-record entry is accepted and kept by the SQL run store.

A new builtin step type has to be classified below (scenario or ``NO_RESULT_FIELDS``).

Each scenario drives the real step through ``engine.run_loop`` on the SQL store (only the external
backends/hosting are faked) and compares what the step returned with what is read back. A new key in a
step result that the store does not know — or silently drops — fails here.
"""

from __future__ import annotations

import json
import sys

import pytest

from fabrikant import engine, llm, runmigrate, runs
from fabrikant.billing import Billing
from fabrikant.runstore import STORE
from fabrikant.runstore_sql import SqlRunStore
from fabrikant.steps import agent as agent_step
from fabrikant.steps import human_gate as human_gate_step
from fabrikant.steps import pr_review as pr_review_step
from fabrikant.steps import review as review_step

ACCEPTANCE = [
    {"criterion": "tests pass", "status": "met", "evidence": "CI green"},
    {"criterion": "works at runtime", "status": "unverifiable", "evidence": ""},
]
FINDINGS = [{"severity": "low", "text": "nit", "suggestion": "rename"}]
VERDICT = {"verdict": "approved", "findings": FINDINGS, "summary": "ok", "acceptance": ACCEPTANCE}


@pytest.fixture
def sql(monkeypatch, runs_dir) -> SqlRunStore:
    store = STORE.backend()
    assert isinstance(store, SqlRunStore)
    return store


class _Provider:
    """Hosting provider with just what an approving ``pr_review`` and ``human_gate`` need."""

    def pr_diff(self, repo, number):
        return "diff --git a/f b/f"

    def post_review(self, repo, number, *, event, body, commit_id="", comments=None):
        return None

    def pr_files(self, repo, number):
        return []

    def get_pr(self, repo, number):
        from fabrikant.hosting.base import PullRequest

        return PullRequest(
            number=number,
            title="t",
            body="",
            state="open",
            labels=[],
            url="",
            head_ref="dev",
            head_sha="a" * 40,
            base_ref="main",
            author="someone-else",  # ≠ reviewer → no own-PR downgrade
        )

    def list_reviews(self, repo, number):
        return []

    def authenticated_login(self):
        return "reviewer-login"


@pytest.fixture
def fake_backends(monkeypatch):
    """Fake agent/LLM backends and hosting; the usage and review builders stay the real ones."""

    def _usage():
        last = {"tokens": {"input": 10, "output": 2, "cache_read": 4, "cache_write": 1}, "cost": 0.5}
        return agent_step._agent_usage(last, "opencode", "m2", billing=Billing.API)

    def _reviewer(ctx, step, emit, backend, prompt):
        return {"ok": True, "output": json.dumps(VERDICT), "usage": _usage()}

    monkeypatch.setattr(review_step, "_step_agent_backend", _reviewer)
    monkeypatch.setattr(pr_review_step, "_step_agent_backend", _reviewer)
    monkeypatch.setattr(pr_review_step, "get_provider", lambda repo, role="dev": _Provider())
    monkeypatch.setattr(human_gate_step, "get_provider", lambda repo: _Provider())
    monkeypatch.setattr(engine, "_step_agent", lambda ctx, step, emit: {"ok": True, "usage": _usage()})
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "dummy")
    monkeypatch.setenv("FABRIKANT_LLM_DUMMY_URL", "http://127.0.0.1:1/v1/chat/completions")
    monkeypatch.setenv("FABRIKANT_LLM_DUMMY_MODEL", "test-model")
    monkeypatch.setattr(
        llm,
        "complete",
        lambda *a, **kw: {
            "text": '{"gate_critical": false, "gate_reason": ""}',
            "finish_reason": "stop",
            "usage": llm._usage({"prompt_tokens": 3}),
        },
    )
    llm.reset_cache()


def _spec(projects_dir, tmp_path, *steps: dict) -> str:
    name = "fields"
    loop = {"steps": list(steps)}
    # JSON is valid YAML — no hand-built indentation.
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        json.dumps({"name": name, "root": str(tmp_path), "loops": {"t": loop}})
    )
    return name


def _record_results(monkeypatch) -> dict[str, dict]:
    """Capture the raw result of every dispatched step, keyed by step name."""
    results: dict[str, dict] = {}
    dispatch = engine._dispatch_step

    def _spy(ctx, step, emit):
        res = dispatch(ctx, step, emit)
        results[step.get("name", "")] = json.loads(json.dumps(res, default=str))  # snapshot
        return res

    monkeypatch.setattr(engine, "_dispatch_step", _spy)
    return results


def _comparable(value):
    """The store treats None/missing and empty lists alike (see ``fabrikant.runstore_sql``)."""
    if isinstance(value, dict):
        return {k: _comparable(v) for k, v in value.items() if v not in (None, [])}
    if isinstance(value, list):
        return [_comparable(v) for v in value]
    return value


SHELL_VERDICT_CMD = f"{sys.executable} -c \"print('::fabrikant-verdict::fail')\""

# step definition → the structured result fields its scenario must produce
SCENARIOS = {
    "review": ({"type": "review", "model": "m2", "target": "some work"}, {"review", "usage"}),
    "pr_review": ({"type": "pr_review", "model": "m2", "repo": "o/r", "pr": "7"}, {"review", "usage"}),
    "agent": ({"type": "agent", "prompt": "x"}, {"usage"}),
    "llm": ({"type": "llm", "prompt": "x"}, {"usage"}),
    "human_gate": ({"type": "human_gate", "repo": "o/r", "pr": "7"}, {"usage"}),
    "verify": ({"type": "verify", "checks": [{"name": "c", "type": "shell", "cmd": "echo hi"}]}, {"verify"}),
    "shell": ({"type": "shell", "cmd": SHELL_VERDICT_CMD}, {"verdict"}),
}


# builtin step types whose results carry none of ``engine.STEP_RESULT_FIELDS``
NO_RESULT_FIELDS = {"alert_route", "escalation", "git", "http", "issue", "notify", "pr", "pr_merge", "state"}


def test_every_builtin_step_type_is_covered_by_the_guard():
    assert set(engine._builtin_handlers()) == set(SCENARIOS) | NO_RESULT_FIELDS


def test_engine_result_fields_are_all_known_to_the_store():
    from fabrikant import runstore_sql

    stored = {*runstore_sql._STEP_FIELDS, *runstore_sql._STEP_NESTED}
    assert set(engine.STEP_RESULT_FIELDS) <= stored


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_step_fields_survive_pause_and_round_trip(scenario, sql, projects_dir, tmp_path, fake_backends, monkeypatch):
    """The step runs, the run pauses at a following gate (persist), and nothing is lost on read."""
    step, expected_fields = SCENARIOS[scenario]
    gate = {"name": "gate", "type": "shell", "cmd": "echo done", "approval": True}
    name = _spec(projects_dir, tmp_path, {"name": "s", **step}, gate)
    results = _record_results(monkeypatch)

    rec = engine.run_loop(name, "t")

    stored = sql.get_record(rec["id"], name)
    assert stored is not None and stored["status"] == "needs_approval", stored
    emitted = {k: v for k, v in results["s"].items() if k in engine.STEP_RESULT_FIELDS and v is not None}
    assert expected_fields <= set(emitted)
    assert _comparable({k: stored["steps"][0].get(k) for k in emitted}) == _comparable(emitted)


@pytest.mark.parametrize("step_type", ["review", "pr_review"])
def test_acceptance_is_stored_and_typed(step_type, sql, projects_dir, tmp_path, fake_backends):
    name = _spec(projects_dir, tmp_path, {"name": "s", **SCENARIOS[step_type][0]})

    rec = engine.run_loop(name, "t")

    assert rec["status"] == "pass"
    assert runs.get_run(rec["id"], name)["steps"][0]["review"]["acceptance"] == ACCEPTANCE
    run = sql.get(rec["id"], name)
    assert run is not None and run.steps[0].review is not None
    assert [(a.criterion, a.status, a.evidence) for a in run.steps[0].review.acceptance] == [
        (a["criterion"], a["status"], a["evidence"]) for a in ACCEPTANCE
    ]


def test_pod_diagnostics_and_liveness_survive_round_trip(sql, monkeypatch):
    """ADR 0081: pod diagnostics + idle/byte counts of a failed sandboxed step are kept in
    the step record (not silently dropped) and typed on the model; secrets are masked."""
    from fabrikant import secrets

    monkeypatch.setattr(secrets, "_runtime_secrets", ["topsecretvalue"])
    diag = {
        "pod": "fab-exec-1",
        "phase": "Failed",
        "containers": [
            {
                "name": "sandbox",
                "restart_count": 2,
                "ready": False,
                "terminated": {"reason": "OOMKilled", "exit_code": 137, "message": "x"},
            }
        ],
        "log_tail": "saw topsecretvalue in the pod",
    }
    step = {
        "name": "a",
        "type": "agent",
        "status": "fail",
        "pod_diagnostics": diag,
        "idle_s": 901.0,
        "output_bytes": 0,
    }
    sql.create("p", "r1", {"loop": "l", "status": "fail", "steps": [step]})

    stored = sql.get_record("r1", "p")
    assert stored is not None
    got = stored["steps"][0]
    assert got["pod_diagnostics"]["pod"] == "fab-exec-1"
    assert got["pod_diagnostics"]["containers"][0]["terminated"]["reason"] == "OOMKilled"
    assert "topsecretvalue" not in json.dumps(got["pod_diagnostics"])
    assert got["idle_s"] == 901.0 and got["output_bytes"] == 0

    run = sql.get("r1", "p")
    assert run is not None and run.steps[0].pod_diagnostics["pod"] == "fab-exec-1"
    assert run.steps[0].idle_s == 901.0 and run.steps[0].output_bytes == 0


def test_json_records_with_acceptance_migrate_to_sql(tmp_path):
    runs_dir = tmp_path / "old-runs"
    (runs_dir / "p").mkdir(parents=True)
    review = {"verdict": "approved", "model": "m", "findings": [], "acceptance": ACCEPTANCE, "summary": "ok"}
    record = {
        "id": "r1",
        "loop": "l",
        "status": "pass",
        "steps": [{"name": "r", "type": "review", "status": "pass", "review": review}],
    }
    (runs_dir / "p" / "r1.json").write_text(json.dumps(record))

    report = runmigrate.migrate_runs(runs_dir, tmp_path / "none.db", f"sqlite:///{tmp_path / 'new.db'}")

    assert report.ok, report.lines()
    assert report.runs_imported == 1


@pytest.mark.parametrize("pause", [False, True], ids=["run-end", "approval-pause"])
def test_unstorable_record_ends_the_run_as_error(pause, sql, projects_dir, tmp_path, monkeypatch):
    """A record the store rejects must not leave the run ``running`` forever."""
    monkeypatch.setattr(engine, "_step_agent", lambda ctx, step, emit: {"ok": True, "usage": {"no_such_column": 1}})
    steps: list[dict] = [{"name": "a", "type": "agent", "prompt": "x"}]
    if pause:
        steps.append({"name": "gate", "type": "shell", "cmd": "echo", "approval": True})
    name = _spec(projects_dir, tmp_path, *steps)

    rec = engine.run_loop(name, "t")

    assert rec["status"] == "error"
    stored = sql.get_record(rec["id"], name)
    assert stored is not None and stored["status"] == "error"
    assert "no_such_column" in stored["error"]
    assert stored["failure_kind"] == "environment" and stored["finished"]


def test_review_texts_are_redacted(sql, monkeypatch):
    from fabrikant import secrets

    monkeypatch.setattr(secrets, "_runtime_secrets", ["topsecretvalue"])
    review = {
        "verdict": "approved",
        "summary": "saw topsecretvalue",
        "findings": [{"severity": "low", "text": "topsecretvalue", "suggestion": "drop topsecretvalue"}],
        "acceptance": [{"criterion": "no topsecretvalue", "status": "met", "evidence": "topsecretvalue"}],
    }
    step = {"name": "r", "type": "review", "status": "pass", "review": review}

    sql.create("p", "r1", {"loop": "l", "status": "pass", "steps": [step]})

    assert "topsecretvalue" not in json.dumps(sql.get_record("r1"))
