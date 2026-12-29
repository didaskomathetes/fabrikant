"""Run lifecycle through the real engine on the SQL run store (ADR 0034).

Nothing between engine, store and the read paths is stubbed: success → golden/eval/replay, failure →
retry chain → attempt, approval pause → approve/reject.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import timedelta

from helpers import not_none, stored_run

from fabrikant import chat, cli, config, engine, golden, mcp_server, replay, retry_chains, runs
from fabrikant.decisions.model import Actor
from fabrikant.retry_chains import ChainState, ChainStore
from fabrikant.runstore import STORE

PROJECT = "life"
CRON = "*/10 * * * *"
EXIT_TRANSIENT = 75  # EX_TEMPFAIL → failure class `transient` (ADR 0035)
WAIT_S = 20.0


def _spec(projects_dir, tmp_path, *steps: dict, **loop_options) -> None:
    """Project ``life`` with one loop ``t``; ``worktree: false`` keeps git out of the picture."""
    loop = {"worktree": False, "steps": list(steps), **loop_options}
    # JSON is valid YAML — no hand-built indentation.
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(
        json.dumps({"name": PROJECT, "root": str(tmp_path), "loops": {"t": loop}})
    )


def _shell(name: str, cmd: str, **options) -> dict:
    return {"type": "shell", "name": name, "cmd": cmd, **options}


def _wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def _step_states(record: dict) -> list[tuple[str, str]]:
    return [(s["name"], s["status"]) for s in record["steps"]]


def _pin_step_durations(run_id: str, duration_s: float) -> None:
    """Set one controlled duration on every step of a stored run, independent of wall-clock time."""
    stored = stored_run(run_id, PROJECT)
    for step in stored["steps"]:
        step["duration_s"] = duration_s
    STORE.update_fields(PROJECT, run_id, {"steps": stored["steps"]})


def _read_everywhere(run_id: str, capsys) -> None:
    """The read paths of the UI/API, CLI and MCP all find the run."""
    assert not_none(runs.find_run(run_id, PROJECT)).id == run_id
    assert run_id in [r["id"] for r in runs.list_runs(PROJECT)]
    assert mcp_server.get_run_tool(run_id, PROJECT)["id"] == run_id
    cli.main(["runs", "--project", PROJECT])
    assert run_id in capsys.readouterr().out


def test_run_record_stores_effective_sandbox_images(projects_dir, tmp_path, monkeypatch):
    monkeypatch.delenv("FABRIKANT_SANDBOX", raising=False)
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_NODE", "node@sha256:aaa")
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_GODOT", "godot@sha256:bbb")
    (projects_dir / f"{PROJECT}.fabrikant.yaml").write_text(
        json.dumps(
            {
                "name": PROJECT,
                "root": str(tmp_path),
                "sandbox": {"image": "node"},
                "loops": {
                    "t": {
                        "worktree": False,
                        "steps": [
                            {"type": "shell", "name": "build", "cmd": "true"},
                            {"type": "shell", "name": "lint", "cmd": "true", "image": "godot"},
                        ],
                    }
                },
            }
        )
    )
    record = engine.run_loop(PROJECT, "t")
    assert record["status"] == "pass"
    assert record["sandbox"]["image"] == "node@sha256:aaa"
    assert record["sandbox"]["step_images"] == ["node@sha256:aaa", "godot@sha256:bbb"]
    stored = stored_run(record["id"], PROJECT)
    assert stored["sandbox"] == record["sandbox"]
    # The sandbox is off here: the dedicated image provenance field stays empty (#415).
    assert record["sandbox_image"] == ""
    assert stored["sandbox_image"] == ""
    assert runs.find_run(record["id"], PROJECT).sandbox_image == ""


def test_run_record_records_resolved_sandbox_image_when_enabled(projects_dir, tmp_path, monkeypatch):
    """#415: an enabled run stores the resolved (digest-pinned) image reference on its record."""
    from fabrikant import engine_setup

    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_NODE", "node@sha256:aaa")
    spec = {
        "name": PROJECT,
        "root": str(tmp_path),
        "sandbox": {"image": "node"},
        "loops": {
            "t": {"worktree": False, "steps": [{"type": "shell", "name": "build", "cmd": "true", "image": "godot"}]}
        },
    }
    spec_file = projects_dir / f"{PROJECT}.fabrikant.yaml"
    spec_file.write_text(json.dumps(spec))
    spec["_path"] = str(spec_file)
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_GODOT", "godot@sha256:bbb")
    from fabrikant.hosting import spec_context

    start = engine_setup.RunStart(project_name=PROJECT, loop_name="t")
    with spec_context(spec):
        record = engine_setup._new_record(spec, spec["loops"]["t"], start, "r-sandbox-image")
    assert record["sandbox_image"] == "node@sha256:aaa"
    assert record["spec_hash"]


def test_successful_run_golden_eval_and_replay(projects_dir, tmp_path, capsys, monkeypatch):
    _spec(projects_dir, tmp_path, _shell("build", "echo built"), _shell("check", "true"))

    record = engine.run_loop(PROJECT, "t", note="first")

    assert record["status"] == "pass"
    stored = stored_run(record["id"], PROJECT)
    assert _step_states(stored) == [("build", "pass"), ("check", "pass")]
    assert stored["finished"] and stored["note"] == "first"
    _read_everywhere(record["id"], capsys)

    # Pin durations in the run records so the vacuous-duration check cannot depend on runner load.
    controlled_s = 60.0
    _pin_step_durations(record["id"], controlled_s)
    real_replay = replay.replay_run

    def replay_with_controlled_durations(*args, **kwargs):
        original, again = real_replay(*args, **kwargs)
        _pin_step_durations(again["id"], controlled_s)
        return original, stored_run(again["id"], PROJECT)

    monkeypatch.setattr(replay, "replay_run", replay_with_controlled_durations)

    golden.save_golden(PROJECT, "t", golden.capture_golden(PROJECT, "t", record["id"]))
    assert golden.golden_for_run(record["id"]) == (PROJECT, "t")

    _, baseline, evaluated, differences = golden.run_eval(PROJECT, "t")
    assert baseline["id"] == record["id"] and differences == []
    assert stored_run(evaluated["id"], PROJECT)["replay_of"] == record["id"]
    assert [s["duration_s"] for s in stored_run(evaluated["id"], PROJECT)["steps"]] == [controlled_s, controlled_s]

    original, again = replay.replay_run(record["id"], project=PROJECT)
    assert original["id"] == record["id"]
    assert stored_run(again["id"], PROJECT)["replay_of"] == record["id"]
    assert _step_states(again) == _step_states(stored)


def test_pause_approve_resumes_with_the_stored_variables(projects_dir, tmp_path, capsys):
    out_file = tmp_path / "out"
    _spec(
        projects_dir,
        tmp_path,
        _shell("prepare", "echo ready"),
        _shell("deploy", f"echo {{target}} {{count}} > {out_file}", approval=True),
    )
    paused = engine.run_loop(PROJECT, "t", initial_vars={"target": "prod", "count": 3})

    assert paused["status"] == "needs_approval"
    assert [r["id"] for r in runs.pending_approvals(PROJECT)] == [paused["id"]]
    assert mcp_server.list_approvals(PROJECT).approvals[0].id == paused["id"]

    # The run gate is a step_run decision request (ADR 0078): approving it wakes the run.
    _, resumed = chat.decide_run_gate(PROJECT, paused["id"], True, None, actor=Actor.human("anna", "operator"))
    assert resumed is True
    _wait_for(lambda: stored_run(paused["id"])["status"] == "pass", "the resumed run to pass")
    _wait_for(lambda: paused["id"] not in chat._resume_workers, "the resume worker to end")

    final = stored_run(paused["id"], PROJECT)
    assert final["approved_by"] == "anna" and final["resumed"] is True
    assert _step_states(final)[-1] == ("deploy", "pass")
    assert out_file.read_text().split() == ["prod", "3"]
    assert runs.pending_approvals(PROJECT) == []
    _read_everywhere(paused["id"], capsys)


def test_pause_reject_ends_the_run(projects_dir, tmp_path):
    marker = tmp_path / "deployed"
    _spec(projects_dir, tmp_path, _shell("deploy", f"touch {marker}", approval=True))
    paused = engine.run_loop(PROJECT, "t")

    _, resumed = chat.decide_run_gate(PROJECT, paused["id"], False, "not today", actor=Actor.human("bob", "operator"))

    assert resumed is False
    final = stored_run(paused["id"], PROJECT)
    assert (final["status"], final["rejected_by"]) == ("rejected", "bob")
    assert runs.pending_approvals(PROJECT) == []
    assert not marker.exists()
    # A decided run cannot be approved afterwards.
    assert chat.decide_run_gate(PROJECT, paused["id"], True, None, actor=Actor.human("bob", "operator"))[1] is False


class _InlinePool:
    """Worker pool that runs submitted attempts on demand in the test thread."""

    def __init__(self):
        self.jobs: list[Callable[[], object]] = []

    def submit(self, fn, *args, **kwargs):
        self.jobs.append(lambda: fn(*args, **kwargs))


def test_failed_run_opens_a_retry_chain_and_the_attempt_resolves_it(projects_dir, tmp_path, monkeypatch):
    marker = tmp_path / "second-time"
    # Fails transiently the first time, succeeds the second time.
    flaky = f"test -e {marker} || (touch {marker}; exit {EXIT_TRANSIENT})"
    _spec(
        projects_dir,
        tmp_path,
        _shell("flaky", flaky),
        triggers=[{"type": "cron", "cron": CRON}],
        retry={"max": 2, "backoff": ["1m"]},
    )

    first = engine.run_loop(PROJECT, "t", trigger="cron")

    assert (first["status"], first["failure_kind"]) == ("fail", "transient")
    stored = stored_run(first["id"], PROJECT)
    assert stored["trigger_key"] == f"cron:{CRON}"
    chain = not_none(ChainStore().get(PROJECT, "t", stored["trigger_key"]))
    assert (chain.state, chain.last_run_id) == (ChainState.PENDING, first["id"])

    pool = _InlinePool()
    monkeypatch.setattr(engine, "_get_run_pool", lambda: pool)
    later = config.utcnow() + timedelta(days=1)
    monkeypatch.setattr(config, "utcnow", lambda: later)
    [attempt_id] = retry_chains.start_due_attempts()
    for job in pool.jobs:
        job()

    attempt = stored_run(attempt_id, PROJECT)
    assert (attempt["status"], attempt["attempt"], attempt["retry_of"]) == ("pass", 1, first["id"])
    assert not_none(ChainStore().get(PROJECT, "t", stored["trigger_key"])).state is ChainState.RESOLVED


def test_concurrent_decisions_on_a_paused_run_have_one_winner(projects_dir, tmp_path):
    """Several rejects at once (UI, chat, CLI): the store lets exactly one through."""
    _spec(projects_dir, tmp_path, _shell("deploy", "true", approval=True))
    paused = engine.run_loop(PROJECT, "t")
    actors = [f"user{i}" for i in range(6)]
    barrier = threading.Barrier(len(actors))
    winners: list[str] = []

    def reject(actor: str) -> None:
        record = stored_run(paused["id"], PROJECT)
        barrier.wait(WAIT_S)
        try:
            engine.STORE.reject(PROJECT, paused["id"], record, actor)
        except engine.PreconditionError:
            return
        winners.append(actor)

    threads = [threading.Thread(target=reject, args=(a,)) for a in actors]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT_S)

    assert len(winners) == 1
    assert stored_run(paused["id"], PROJECT)["rejected_by"] == winners[0]
