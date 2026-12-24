"""Engine: builder tracking (last agent model + backend) for review/pr_review."""

from __future__ import annotations

import json

from fabrikant import connections, engine
from fabrikant.connections import Connection, ConnectionKind
from fabrikant.decisions import service
from fabrikant.decisions.model import Actor
from fabrikant.decisions.runlink import waiting_on


def test_agent_step_records_builder_model_and_backend(runs_dir, projects_dir, tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "bt.fabrikant.yaml").write_text(
        f"name: bt\nroot: {root}\nloops:\n  s:\n    steps:\n"
        "    - name: build\n      type: agent\n      prompt: x\n      variant: medium\n"
        "    - name: after\n      type: shell\n      cmd: 'true'\n"
    )
    seen = {}

    def fake_dispatch(ctx, step, emit):
        if step["type"] == "agent":
            return {"ok": True, "usage": {"model": "builder-m", "provider": "claude_code"}}
        seen.update(ctx)
        return {"ok": True}

    monkeypatch.setattr(engine, "_dispatch_step", fake_dispatch)
    engine.run_loop("bt", "s")
    assert seen["last_agent_model"] == "builder-m"
    assert seen["last_agent_backend"] == "claude_code"
    assert seen["last_agent_variant"] == "medium"
    assert seen["last_agent_connection"] == ""


_SECRET = "sk-ant-api03-builder-tracking"


def _agent_connection(name, **fields):
    connections.save_connection(
        Connection(
            name,
            ConnectionKind.AGENT,
            "claude_code",
            model="sonnet",
            secret=_SECRET,
            auth_mode=fields.pop("auth_mode", "api_key"),
            **fields,
        )
    )


def _run_with_agent(monkeypatch, projects_dir, tmp_path, steps, agent, **run):
    """Run a loop of ``steps`` with the real dispatcher and a fake agent handler; the context the last step sees."""
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "btc.fabrikant.yaml").write_text(
        f"name: btc\nroot: {root}\nloops:\n  s:\n    steps:\n{steps}    - name: after\n      type: shell\n      cmd: 'true'\n"
    )
    seen = {}

    def shell(ctx, step, emit):
        seen.update(ctx)
        return {"ok": True}

    monkeypatch.setattr(engine, "_step_agent", agent)
    monkeypatch.setattr(engine, "_step_shell", shell)
    record = engine.run_loop("btc", "s", **run)
    assert record["status"] == "pass"
    return seen, record


def _session(ctx, step, emit):
    return {"ok": True, "usage": {"model": "sonnet", "provider": "claude_code"}}


_BUILD = "    - name: build\n      type: agent\n      connection: build-conn\n      prompt: x\n"


def test_agent_step_records_builder_connection_name(runs_dir, projects_dir, tmp_path, monkeypatch):
    _agent_connection("build-conn")
    seen, record = _run_with_agent(monkeypatch, projects_dir, tmp_path, _BUILD, _session)
    assert seen["last_agent_backend"] == "claude_code"
    assert seen["last_agent_connection"] == "build-conn"
    leaked = [k for k, v in seen.items() if _SECRET in str(v)]
    assert not leaked, "the secret is in the run context"
    assert record["vars"]["last_agent_connection"] == "build-conn"
    in_record = _SECRET in json.dumps(record, default=str)
    assert not in_record, "the secret is in the run record"


def test_builder_connection_is_the_one_the_session_started_with(runs_dir, projects_dir, tmp_path, monkeypatch):
    _agent_connection("first", is_default=True)

    def switch_default(ctx, step, emit):
        _agent_connection("second", is_default=True)
        return _session(ctx, step, emit)

    steps = "    - name: build\n      type: agent\n      prompt: x\n"
    seen, _ = _run_with_agent(monkeypatch, projects_dir, tmp_path, steps, switch_default)
    assert seen["last_agent_connection"] == "first"


def test_agent_step_without_a_provider_keeps_the_earlier_builder(runs_dir, projects_dir, tmp_path, monkeypatch):
    _agent_connection("build-conn")

    def agent(ctx, step, emit):
        return _session(ctx, step, emit) if step["name"] == "build" else {"ok": True, "output": "legacy"}

    steps = _BUILD + "    - name: legacy\n      type: agent\n      variant: high\n      prompt: x\n"
    seen, _ = _run_with_agent(monkeypatch, projects_dir, tmp_path, steps, agent)
    assert (seen["last_agent_backend"], seen["last_agent_model"]) == ("claude_code", "sonnet")
    assert (seen["last_agent_connection"], seen["last_agent_variant"]) == ("build-conn", "")
    assert seen["last_agent_output"] == "legacy"


def test_start_variable_cannot_set_the_builder_connection(runs_dir, projects_dir, tmp_path, monkeypatch):
    start = {"last_agent_connection": "stored", "topic": "t"}
    seen, record = _run_with_agent(monkeypatch, projects_dir, tmp_path, "", _session, initial_vars=start)
    assert seen["topic"] == "t"
    assert "last_agent_connection" not in seen
    assert "last_agent_connection" not in record["vars"]


def test_builder_connection_survives_a_pause(runs_dir, projects_dir, tmp_path, monkeypatch):
    _agent_connection("build-conn")
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "btp.fabrikant.yaml").write_text(
        f"name: btp\nroot: {root}\nloops:\n  s:\n    steps:\n{_BUILD}"
        "    - name: gated\n      type: shell\n      approval: true\n      cmd: 'true'\n"
    )
    seen = {}

    def shell(ctx, step, emit):
        seen.update(ctx)
        return {"ok": True}

    monkeypatch.setattr(engine, "_step_agent", _session)
    monkeypatch.setattr(engine, "_step_shell", shell)
    paused = engine.run_loop("btp", "s")
    assert paused["status"] == "needs_approval" and not seen
    service.respond(waiting_on(paused), "approve", actor=Actor.human("ann", "operator"), note="ok")
    resumed = engine.run_loop("btp", "s", resume_id=paused["id"], initial_vars={"last_agent_connection": "forged"})
    assert resumed["status"] == "pass"
    assert seen["last_agent_connection"] == "build-conn"


def test_default_repo_reaches_dispatched_step_and_verify_checks(runs_dir, projects_dir, tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "dr.fabrikant.yaml").write_text(
        f"name: dr\nroot: {root}\ngithub: o/r\nloops:\n  s:\n    steps:\n"
        "    - name: v\n      type: verify\n      checks:\n        - {type: pr_merge}\n        - {type: shell, cmd: 'true'}\n"
        "    - name: p\n      type: pr\n"
    )
    seen = {}

    def fake_dispatch(ctx, step, emit):
        seen[step["type"]] = step
        return {"ok": True}

    monkeypatch.setattr(engine, "_dispatch_step", fake_dispatch)
    engine.run_loop("dr", "s")
    assert seen["pr"]["repo"] == "o/r"
    assert seen["verify"]["checks"][0]["repo"] == "o/r"
    assert "repo" not in seen["verify"]["checks"][1]


def test_default_repo_reaches_nested_check_through_real_dispatcher(runs_dir, projects_dir, tmp_path, monkeypatch):
    """Real dispatcher + verify handler: a pr_merge check nested in verify gets the project's github:."""
    from fabrikant.steps import pr_merge

    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "dr2.fabrikant.yaml").write_text(
        f"name: dr2\nroot: {root}\ngithub: o/r\nloops:\n  s:\n    steps:\n"
        "    - name: v\n      type: verify\n      checks:\n        - {type: pr_merge}\n"
    )
    repos = []

    def fake_provider(repo):
        repos.append(repo)
        raise RuntimeError("stop after repo lookup")

    monkeypatch.setattr(pr_merge, "get_provider", fake_provider)
    engine.run_loop("dr2", "s")
    assert repos == ["o/r"]
