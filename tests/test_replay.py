"""Replay (ADR 0061, Issue #129): deterministic re-execution of a finished run.

Covers `replay_run` (pinned inputs, terminal-status guard, spec/loop checks),
`_pinned_vars` (derived-key filtering), `diff_runs` (report rendering) and the
`fabrikant replay` CLI command.
"""

from __future__ import annotations

import json

import pytest
from helpers import put_run

from fabrikant import cli, replay, sandbox

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).


def _write_spec(projects_dir, name="p", root=None, loops=None):
    """Minimal valid spec (same shape as test_cli._write_spec)."""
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


_DEFAULT_SANDBOX = object()


def _write_run(runs_dir, project, rid, status="pass", loop="l", sandbox=_DEFAULT_SANDBOX, **extra):
    rec = {
        "id": rid,
        "project": project,
        "loop": loop,
        "status": status,
        "started": "2024-01-01T00:00:00Z",
        "spec_hash": "abc123def456",
        "vars": {},
        "steps": [],
    }
    if sandbox is _DEFAULT_SANDBOX:
        from fabrikant.sandbox import SandboxEnvironment

        rec["sandbox"] = SandboxEnvironment.current().to_dict()
    elif sandbox is not None:
        rec["sandbox"] = sandbox
    rec.update(extra)
    put_run(project, rec)
    return rec


def _fake_replay_record(orig):
    return {
        "id": "replay-1",
        "project": orig["project"],
        "loop": orig["loop"],
        "status": "pass",
        "spec_hash": orig.get("spec_hash", ""),
        "replay_of": orig["id"],
        "steps": [dict(s) for s in orig.get("steps", [])],
    }


# ------------------------------------------------------------------ _pinned_vars
def test_pinned_vars_filters_derived_and_env():
    record = {
        "vars": {
            "issue_number": 42,
            "issue_title": "t",
            "workdir": "/old/workdir",
            "run_id": "orig-1",
            "branch": "main",
            "head": "sha",
            "project": "p",
            "root": "/root",
            "loop": "l",
            "trigger": "on_issue:#42",
            "note": "n",
            "fabrikant_home": "/home",
            "fabrikant_scripts": "/pkg/scripts",
            "fabrikant_python": "/venv/bin/python",
            "spec_path": "/x.fabrikant.yaml",
            "env_key": "from-env",
            "emitted": "value",
        }
    }
    spec = {"env": {"env_key": "from-env"}}
    pinned = replay._pinned_vars(record, spec)
    assert pinned == {"issue_number": 42, "issue_title": "t", "emitted": "value"}


def test_pinned_vars_empty_when_only_derived():
    record = {"vars": {"workdir": "/x", "run_id": "r", "project": "p"}}
    assert replay._pinned_vars(record, {}) == {}


# ------------------------------------------------------------------ replay_run
def test_replay_run_pins_inputs(projects_dir, runs_dir, monkeypatch):
    _write_spec(projects_dir, "p", loops={"l": {"steps": [{"type": "shell", "cmd": "true"}]}})
    orig = _write_run(
        runs_dir,
        "p",
        "orig-1",
        status="pass",
        loop="l",
        vars={"issue_number": 7, "workdir": "/old", "run_id": "orig-1"},
        steps=[{"name": "s", "type": "shell", "status": "pass", "summary": "ok"}],
    )
    calls = []

    def _fake_run_loop(*args, **kwargs):
        calls.append((args, kwargs))
        return _fake_replay_record(orig)

    monkeypatch.setattr(replay, "run_loop", _fake_run_loop)
    o, r = replay.replay_run("orig-1", project="p", actor="tester", held_scope="p")
    assert o["id"] == "orig-1" and r["id"] == "replay-1"
    args, kwargs = calls[0]
    assert args[:2] == ("p", "l")
    assert kwargs["trigger"] == "replay"
    assert kwargs["note"] == "replay of orig-1"
    assert kwargs["operator_note"] == ""  # no original note → no operator instructions in prompts
    assert kwargs["replay_of"] == "orig-1"
    assert kwargs["actor"] == "tester"
    assert kwargs["held_scope"] == "p"
    # Derived keys (workdir, run_id) are filtered out; trigger var is pinned.
    assert kwargs["initial_vars"] == {"issue_number": 7}


def test_replay_run_delivers_original_operator_note_not_replay_label(projects_dir, runs_dir, monkeypatch):
    _write_spec(projects_dir, "p", loops={"l": {"steps": [{"type": "shell", "cmd": "true"}]}})
    orig = _write_run(
        runs_dir,
        "p",
        "orig-1",
        status="pass",
        loop="l",
        vars={"issue_number": 7, "note": "ONLY slice 2", "workdir": "/old"},
        note="relay #7 s1",
    )
    calls = []

    def _fake_run_loop(*args, **kwargs):
        calls.append(kwargs)
        return _fake_replay_record(orig)

    monkeypatch.setattr(replay, "run_loop", _fake_run_loop)
    replay.replay_run("orig-1", project="p")
    assert calls[0]["note"] == "replay of orig-1"  # display label stays
    assert calls[0]["operator_note"] == "ONLY slice 2"  # prompts get the original operator note
    assert calls[0]["replay_of"] == "orig-1"


def test_replay_run_keeps_empty_operator_note_over_generated_display_note(projects_dir, runs_dir, monkeypatch):
    _write_spec(projects_dir, "p", loops={"l": {"steps": [{"type": "shell", "cmd": "true"}]}})
    orig = _write_run(
        runs_dir,
        "p",
        "orig-1",
        status="pass",
        loop="l",
        vars={"note": ""},
        note="one-time (scheduled 15:05): generated",
    )
    calls = []

    def _fake_run_loop(*args, **kwargs):
        calls.append(kwargs)
        return _fake_replay_record(orig)

    monkeypatch.setattr(replay, "run_loop", _fake_run_loop)
    replay.replay_run("orig-1", project="p")
    assert calls[0]["note"] == "replay of orig-1"
    assert calls[0]["operator_note"] == ""


def test_replay_run_legacy_record_falls_back_to_record_note(projects_dir, runs_dir, monkeypatch):
    _write_spec(projects_dir, "p", loops={"l": {"steps": [{"type": "shell", "cmd": "true"}]}})
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", vars={}, note="LEGACY NOTE")
    calls = []

    def _fake_run_loop(*args, **kwargs):
        calls.append(kwargs)
        return _fake_replay_record(orig)

    monkeypatch.setattr(replay, "run_loop", _fake_run_loop)
    replay.replay_run("orig-1", project="p")
    assert calls[0]["operator_note"] == "LEGACY NOTE"


def test_replay_run_keeps_original_note_origin_untrusted(projects_dir, runs_dir, monkeypatch):
    _write_spec(projects_dir, "p", loops={"l": {"steps": [{"type": "shell", "cmd": "true"}]}})
    orig = _write_run(
        runs_dir,
        "p",
        "orig-1",
        status="pass",
        loop="l",
        vars={},
        note="MCP NOTE",
        note_origin="mcp",
        trigger="approve",
    )
    calls = []

    def _fake_run_loop(*args, **kwargs):
        calls.append(kwargs)
        return _fake_replay_record(orig)

    monkeypatch.setattr(replay, "run_loop", _fake_run_loop)
    replay.replay_run("orig-1", "p")
    assert calls[0]["note"] == "replay of orig-1"
    assert calls[0]["operator_note"] == "MCP NOTE"
    assert calls[0]["note_origin"] == "mcp"

    # Legacy record without note_origin, started through MCP, is also replayed untrusted.
    legacy = _write_run(runs_dir, "p", "orig-2", status="pass", loop="l", vars={}, note="OLD", trigger="mcp")
    calls.clear()
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: calls.append(k) or _fake_replay_record(legacy))
    replay.replay_run("orig-2", "p")
    assert calls[0]["note_origin"] == "mcp"


def test_replay_run_unknown_run(projects_dir, runs_dir):
    _write_spec(projects_dir, "p")
    with pytest.raises(replay.ReplayError, match="not found"):
        replay.replay_run("nope", project="p")


@pytest.mark.parametrize("status", ["queued", "running", "needs_approval"])
def test_replay_run_non_terminal_refused(projects_dir, runs_dir, status):
    _write_spec(projects_dir, "p")
    _write_run(runs_dir, "p", "r1", status=status)
    with pytest.raises(replay.ReplayError, match="not terminal"):
        replay.replay_run("r1", project="p")


def test_replay_run_project_gone(projects_dir, runs_dir):
    # Run exists but its project spec is not loadable.
    _write_run(runs_dir, "ghost", "r1", status="pass")
    with pytest.raises(replay.ReplayError, match="not loadable"):
        replay.replay_run("r1", project="ghost")


def test_replay_run_loop_gone(projects_dir, runs_dir):
    _write_spec(projects_dir, "p", loops={"other": {"steps": [{"type": "shell", "cmd": "true"}]}})
    _write_run(runs_dir, "p", "r1", status="pass", loop="missing")
    with pytest.raises(replay.ReplayError, match="no longer exists"):
        replay.replay_run("r1", project="p")


# ------------------------------------------------------------------ diff_runs
def _orig_replay_pair(orig_overrides=None, replay_overrides=None):
    orig = {
        "id": "o",
        "status": "pass",
        "spec_hash": "h1",
        "steps": [{"name": "a", "type": "shell", "status": "pass", "summary": "x", "verdict": ""}],
    }
    rep = {
        "id": "r",
        "status": "pass",
        "spec_hash": "h1",
        "steps": [{"name": "a", "type": "shell", "status": "pass", "summary": "x", "verdict": ""}],
    }
    orig.update(orig_overrides or {})
    rep.update(replay_overrides or {})
    return orig, rep


def test_diff_runs_identical():
    o, r = _orig_replay_pair()
    out = replay.diff_runs(o, r)
    assert "spec_hash: h1 == h1  (match)" in out
    assert "status: pass == pass" in out
    assert "step 0 a [shell]: pass == pass" in out
    assert "!=" not in out


def test_diff_runs_status_differs():
    o, r = _orig_replay_pair(replay_overrides={"status": "fail", "failure_kind": "transient"})
    out = replay.diff_runs(o, r)
    assert "status: pass != fail" in out
    assert "failure_kind (replay): transient" in out


def test_diff_runs_spec_hash_mismatch():
    o, r = _orig_replay_pair(replay_overrides={"spec_hash": "h2"})
    out = replay.diff_runs(o, r)
    assert "MISMATCH" in out


def test_diff_runs_step_summary_differs_but_same_status_and_verdict_is_same():
    o, r = _orig_replay_pair(
        replay_overrides={"steps": [{"name": "a", "type": "shell", "status": "pass", "summary": "y", "verdict": ""}]}
    )
    out = replay.diff_runs(o, r)
    assert "step 0 a [shell]: pass == pass" in out
    assert "summary: 'x' != 'y'" in out
    assert "!=" not in out.split("summary:", 1)[0]


def test_diff_runs_step_count_differs():
    o, r = _orig_replay_pair()
    r["steps"].append({"name": "b", "type": "shell", "status": "pass", "summary": "", "verdict": ""})
    out = replay.diff_runs(o, r)
    assert "<missing in original>" in out


# ------------------------------------------------------------------ CLI
def test_cmd_replay_pass(projects_dir, runs_dir, monkeypatch, capsys):
    _write_spec(projects_dir, "p", loops={"l": {"steps": [{"type": "shell", "cmd": "true"}]}})
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l")
    monkeypatch.setattr(
        cli,
        "replay_run",
        lambda run_id, project=None, actor=None, held_scope=None, claim_held=False, original=None, allow_unknown_environment=False: (
            orig,
            _fake_replay_record(orig),
        ),
    )
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: type("C", (), {"scope": "p", "release": lambda self: None})())
    with pytest.raises(SystemExit) as e:
        cli.cmd_replay(type("A", (), {"run_id": "orig-1", "project": None, "yes": True})())
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "PASS" in out
    assert "[replay of orig-1]" in out
    assert "replay diff:" in out


def test_cmd_replay_not_found(projects_dir, runs_dir, capsys):
    with pytest.raises(SystemExit) as e:
        cli.cmd_replay(type("A", (), {"run_id": "nope", "project": None})())
    assert e.value.code == 1
    assert "nicht gefunden" in capsys.readouterr().out


def test_cmd_replay_replay_error(projects_dir, runs_dir, monkeypatch, capsys):
    _write_spec(projects_dir, "p")
    _write_run(runs_dir, "p", "r1", status="running")
    with pytest.raises(SystemExit) as e:
        cli.cmd_replay(type("A", (), {"run_id": "r1", "project": None, "yes": True})())
    assert e.value.code == 1
    assert "not terminal" in capsys.readouterr().out


def _stub_replay(monkeypatch, orig, calls):
    def fake(
        run_id,
        project=None,
        actor=None,
        held_scope=None,
        claim_held=False,
        original=None,
        allow_unknown_environment=False,
    ):
        calls.append(original)
        return orig, _fake_replay_record(orig)

    monkeypatch.setattr(cli, "replay_run", fake)
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: type("C", (), {"scope": "p", "release": lambda self: None})())


def test_cmd_replay_no_tty_without_yes_aborts(projects_dir, runs_dir, monkeypatch, capsys):
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l")
    calls: list = []
    _stub_replay(monkeypatch, orig, calls)
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda self: False})())
    with pytest.raises(SystemExit) as e:
        cli.cmd_replay(type("A", (), {"run_id": "orig-1", "project": None, "yes": False})())
    assert e.value.code == 1
    assert "--yes" in capsys.readouterr().out
    assert calls == []


@pytest.mark.parametrize("answer,executed", [("y", True), ("n", False), ("", False)])
def test_cmd_replay_tty_prompt(projects_dir, runs_dir, monkeypatch, capsys, answer, executed):
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l")
    calls: list = []
    _stub_replay(monkeypatch, orig, calls)
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda self: True})())
    monkeypatch.setattr("builtins.input", lambda prompt="": answer)
    with pytest.raises(SystemExit) as e:
        cli.cmd_replay(type("A", (), {"run_id": "orig-1", "project": None, "yes": False})())
    assert e.value.code == (0 if executed else 1)
    assert bool(calls) is executed
    if executed:
        assert calls[0] is not None and calls[0]["id"] == "orig-1"  # no second lookup


def test_pinned_vars_drops_redacted_values():
    rec = {"vars": {"issue": "42", "token": "[REDACTED]", "mixed": "x [REDACTED] y", "n": 3}}
    assert replay._pinned_vars(rec, {}) == {"issue": "42", "n": 3}


def test_replay_run_uses_given_original(projects_dir, runs_dir, monkeypatch):
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l")
    monkeypatch.setattr(replay, "get_run", lambda *a, **k: pytest.fail("unexpected lookup"))
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: _fake_replay_record(orig))
    assert replay.replay_run("orig-1", original=orig)[0] is orig


# ------------------------------------------------------------------ sandbox environment check
def _clear_sandbox_env(monkeypatch):
    for var in ("FABRIKANT_SANDBOX", "FABRIKANT_SANDBOX_RUNTIME", "FABRIKANT_SANDBOX_IMAGE"):
        monkeypatch.delenv(var, raising=False)


def test_replay_run_refuses_sandbox_mismatch(projects_dir, runs_dir, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    env = {"enabled": True, "runtime": "kubernetes", "image": "example/sandbox:v1"}
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", sandbox=env)
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: pytest.fail("must not run on mismatch"))
    from fabrikant.i18n import t
    from fabrikant.sandbox import SandboxEnvironment

    with pytest.raises(replay.ReplayError) as e:
        replay.replay_run("orig-1", project="p")
    expected = t(
        "replay.sandbox_mismatch",
        run_id="orig-1",
        baseline=SandboxEnvironment.from_dict(env).describe(),
        current=SandboxEnvironment.current().describe(),
    )
    assert str(e.value) == expected
    assert "kubernetes" in str(e.value) and "example/sandbox:v1" in str(e.value)


def test_check_environment_unknown_current_loop_image(monkeypatch, caplog):
    from fabrikant.i18n import t

    _clear_sandbox_env(monkeypatch)
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "docker")
    monkeypatch.delenv("FABRIKANT_SANDBOX_IMAGE_GODOT", raising=False)
    recorded = {"id": "orig-1", "sandbox": {"enabled": True, "runtime": "docker", "image": "node@sha256:aaa"}}
    spec = {"sandbox": {"image": "godot"}}
    loop = {"steps": []}
    with pytest.raises(replay.ReplayEnvironmentError) as e:
        replay._check_environment(recorded, "orig-1", spec=spec, loop=loop)
    assert str(e.value) == t("replay.sandbox_unknown_refused", run_id="orig-1")
    with caplog.at_level("WARNING", logger="fabrikant.replay"):
        replay._check_environment(recorded, "orig-1", spec=spec, loop=loop, allow_unknown_environment=True)
    assert t("replay.sandbox_unknown", run_id="orig-1") in caplog.text


def test_replay_run_refuses_old_run_without_sandbox(projects_dir, runs_dir, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", sandbox=None)
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: pytest.fail("must not run with unknown sandbox"))
    from fabrikant.i18n import t

    with pytest.raises(replay.ReplayEnvironmentError) as e:
        replay.replay_run("orig-1", project="p")
    assert str(e.value) == t("replay.sandbox_unknown_refused", run_id="orig-1")
    assert "--allow-unknown-environment" in str(e.value)


def test_replay_run_allows_unknown_sandbox_with_flag(projects_dir, runs_dir, monkeypatch, caplog):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", sandbox=None)
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: _fake_replay_record(orig))
    with caplog.at_level("WARNING", logger="fabrikant.replay"):
        o, rec = replay.replay_run("orig-1", project="p", allow_unknown_environment=True)
    assert o["id"] == "orig-1" and rec["replay_of"] == "orig-1"
    from fabrikant.i18n import t

    assert t("replay.sandbox_unknown", run_id="orig-1") in caplog.text


def test_cmd_replay_unknown_environment_refused_exits_error(projects_dir, runs_dir, capsys, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", sandbox=None)
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: type("C", (), {"scope": "p", "release": lambda self: None})())
    with pytest.raises(SystemExit) as e:
        cli.cmd_replay(type("A", (), {"run_id": "orig-1", "project": None, "yes": True})())
    assert e.value.code == cli.EXIT_ERROR
    from fabrikant.i18n import t

    assert t("replay.sandbox_unknown_refused", run_id="orig-1") in capsys.readouterr().out


def test_cmd_replay_allow_unknown_environment_warns_and_runs(projects_dir, runs_dir, capsys, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    orig = _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", sandbox=None)
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: type("C", (), {"scope": "p", "release": lambda self: None})())
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: _fake_replay_record(orig))
    with pytest.raises(SystemExit) as e:
        cli.cmd_replay(
            type(
                "A",
                (),
                {"run_id": "orig-1", "project": None, "yes": True, "allow_unknown_environment": True},
            )()
        )
    assert e.value.code == 0
    from fabrikant.i18n import t

    assert t("replay.sandbox_unknown", run_id="orig-1") in capsys.readouterr().out


def test_cmd_replay_environment_mismatch_exits_error(projects_dir, runs_dir, capsys, monkeypatch):
    _clear_sandbox_env(monkeypatch)
    _write_spec(projects_dir, "p")
    env = {"enabled": True, "runtime": "kubernetes", "image": "example/sandbox:v1"}
    _write_run(runs_dir, "p", "orig-1", status="pass", loop="l", sandbox=env)
    monkeypatch.setattr(cli, "claim_run", lambda *a, **k: type("C", (), {"scope": "p", "release": lambda self: None})())
    with pytest.raises(SystemExit) as e:
        cli.cmd_replay(type("A", (), {"run_id": "orig-1", "project": None, "yes": True})())
    assert e.value.code == cli.EXIT_ERROR
    out = capsys.readouterr().out
    from fabrikant.i18n import t

    recorded = sandbox.SandboxEnvironment.from_dict(env)
    assert (
        t(
            "replay.sandbox_mismatch",
            run_id="orig-1",
            baseline=recorded.describe(),
            current=sandbox.SandboxEnvironment.current().describe(),
        )
        in out
    )


def test_replay_run_refuses_effective_step_image_mismatch(projects_dir, runs_dir, monkeypatch):
    for var in ("FABRIKANT_SANDBOX", "FABRIKANT_SANDBOX_RUNTIME", "FABRIKANT_SANDBOX_IMAGE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "docker")
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_NODE", "node@sha256:aaa")
    monkeypatch.setenv("FABRIKANT_SANDBOX_IMAGE_GODOT", "godot@sha256:new")
    root = projects_dir.parent / "proj"
    root.mkdir(parents=True, exist_ok=True)
    (projects_dir / "p.fabrikant.yaml").write_text(
        json.dumps(
            {
                "name": "p",
                "root": str(root),
                "sandbox": {"image": "node"},
                "loops": {"l": {"steps": [{"type": "shell", "cmd": "true", "sandboxed": True, "image": "godot"}]}},
            }
        )
    )
    _write_run(
        runs_dir,
        "p",
        "orig-1",
        status="pass",
        loop="l",
        sandbox={
            "enabled": True,
            "runtime": "docker",
            "image": "node@sha256:aaa",
            "step_images": ["godot@sha256:old"],
        },
    )
    monkeypatch.setattr(replay, "run_loop", lambda *a, **k: pytest.fail("must not run on image mismatch"))
    with pytest.raises(replay.ReplayEnvironmentError) as e:
        replay.replay_run("orig-1", project="p")
    assert "godot@sha256:old" in str(e.value) and "godot@sha256:new" in str(e.value)
