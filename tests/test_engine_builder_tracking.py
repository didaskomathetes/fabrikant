"""Engine: builder tracking (last agent model + backend) for review/pr_review."""

from __future__ import annotations

from fabrikant import engine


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


def test_agent_step_records_builder_connection_name(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant import connections
    from fabrikant.connections import Connection, ConnectionKind

    connections.save_connection(
        Connection("build-conn", ConnectionKind.AGENT, "claude_code", model="sonnet", secret="sk-ant-test")
    )
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "btc.fabrikant.yaml").write_text(
        f"name: btc\nroot: {root}\nloops:\n  s:\n    steps:\n"
        "    - name: build\n      type: agent\n      connection: build-conn\n      prompt: x\n"
        "    - name: after\n      type: shell\n      cmd: 'true'\n"
    )
    seen = {}

    def fake_dispatch(ctx, step, emit):
        if step["type"] == "agent":
            return {"ok": True, "usage": {"model": "sonnet", "provider": "claude_code"}}
        seen.update(ctx)
        return {"ok": True}

    monkeypatch.setattr(engine, "_dispatch_step", fake_dispatch)
    engine.run_loop("btc", "s")
    assert seen["last_agent_backend"] == "claude_code"
    assert seen["last_agent_connection"] == "build-conn"
    assert "sk-ant-test" not in seen.values()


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
