"""Pause/Disable: state, precedence, persistence, until, scheduler skip, API/CLI/chat."""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest
from helpers import not_none

from fabrikant import chat, cli, config, pause, scheduler, specs
from fabrikant.scheduler import Scheduler


@pytest.fixture
def proj(projects_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    root = tmp_path / "root"
    root.mkdir()
    (projects_dir / "p.fabrikant.yaml").write_text(
        f'name: p\nroot: {root}\nloops:\n  l:\n    triggers:\n      - {{type: cron, cron: "* * * * *"}}\n'
        '    steps:\n      - {type: shell, cmd: "true"}\n'
    )
    return "p"


def _future(h=1):
    return (config.utcnow() + timedelta(hours=h)).isoformat()


def _rewrite_until(key, until):
    """Move a stored state's `until` (as a hand-edited legacy file used to) via the store."""
    from fabrikant.runstore import STORE

    project, _, loop = key.partition("/")
    STORE.loop_state_put(project, loop or None, "paused", until)


def test_default_active(proj):
    assert pause.effective_state("p", "l") == "active"
    assert not pause.trigger_blocked("p", "l")
    assert pause.manual_block_reason("p", "l") is None


def test_server_wide_trigger_switch_pauses_all_triggers(proj, monkeypatch):
    monkeypatch.setenv(config.TRIGGERS_ENV, config.TRIGGERS_PAUSED)
    assert pause.trigger_blocked("p", "l")
    assert pause.trigger_block_reason("p", "l") == pause.PAUSED
    assert pause.effective_state("p", "l") == "active"  # not a persisted project state
    assert pause.manual_block_reason("p", "l") is None  # manual runs stay allowed


def test_server_wide_trigger_switch_validation(monkeypatch):
    monkeypatch.setenv(config.TRIGGERS_ENV, "bogus")
    with pytest.raises(ValueError):
        config.configured_triggers()


def test_scheduler_skips_triggers_when_globally_paused(proj, monkeypatch):
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    monkeypatch.setenv(config.TRIGGERS_ENV, config.TRIGGERS_PAUSED)
    Scheduler().tick()
    assert fired == []


def test_paused_blocks_triggers_not_manual(proj):
    pause.set_state("p", "l", "paused", actor="t")
    assert pause.trigger_blocked("p", "l")
    assert pause.manual_block_reason("p", "l") is None


def test_disabled_blocks_manual(proj):
    pause.set_state("p", "l", "disabled", actor="t")
    assert pause.trigger_blocked("p", "l")
    assert "deaktiviert" in not_none(pause.manual_block_reason("p", "l"))


def test_project_beats_loop(proj):
    pause.set_state("p", "l", "disabled", actor="t")
    pause.set_state("p", None, "paused", actor="t")
    assert pause.effective_state("p", "l") == "paused"
    pause.set_state("p", None, "disabled", actor="t")
    pause.set_state("p", "l", "active", actor="t")
    assert pause.effective_state("p", "l") == "disabled"
    assert pause.manual_block_reason("p", "l")


def test_resume_removes_entry(proj):
    pause.set_state("p", None, "paused", actor="t")
    pause.set_state("p", None, "active", actor="t")
    assert pause._load() == {}
    assert pause.get_state("p")["state"] == "active"


def test_persists_and_survives_spec_change(proj, projects_dir):
    pause.set_state("p", "l", "paused", until=_future(), actor="t")
    spec = projects_dir / "p.fabrikant.yaml"
    spec.write_text(spec.read_text() + "\n# edit\n")
    st = pause.get_state("p", "l")  # fresh read from disk = "restart"
    assert st["state"] == "paused" and st["until"]


def test_until_expiry_and_auto_resume_logged(proj):
    pause.set_state("p", "l", "paused", until=_future(), actor="t")
    _rewrite_until("p/l", (config.utcnow() - timedelta(seconds=1)).isoformat())
    assert pause.get_state("p", "l")["state"] == "active"  # lazy
    assert pause.resume_expired() == ["p/l"]
    assert pause.resume_expired() == []
    last = pause.audit_entries()[-1]
    assert last["actor"] == "auto-resume" and last["from"] == "paused" and last["to"] == "active"


def test_audit_log(proj):
    pause.set_state("p", "l", "paused", until=_future(), actor="alice")
    pause.set_state("p", "l", "disabled", actor="bob")
    recs = pause.audit_entries()
    assert [(r["actor"], r["from"], r["to"]) for r in recs] == [
        ("alice", "active", "paused"),
        ("bob", "paused", "disabled"),
    ]
    assert recs[0]["until"] and recs[0]["loop"] == "l" and recs[0]["ts"]


@pytest.mark.parametrize(
    ("loop", "state", "until"),
    [
        ("nope", "paused", None),
        ("l", "bogus", None),
        ("l", "active", _future()),
        ("l", "paused", "garbage"),
        ("l", "paused", "2000-01-01T00:00:00"),
    ],
    # Fixed IDs: _future() in the ID would vary per collection (breaks pytest-xdist).
    ids=["unknown-loop", "bad-state", "active-with-until", "bad-until", "past-until"],
)
def test_set_state_validation(proj, loop, state, until):
    with pytest.raises(ValueError):
        pause.set_state("p", loop, state, until=until)


def test_unknown_project(proj):
    with pytest.raises(ValueError, match="unbekannt"):
        pause.set_state("zzz", None, "paused")


def test_naive_until_is_utc(proj):
    naive = (config.utcnow() + timedelta(hours=1)).replace(tzinfo=None).isoformat()
    assert pause.parse_until(naive).endswith("+00:00")
    assert pause.parse_until(None) is None


def test_broken_state_file_is_empty(proj):
    pause._states_path().parent.mkdir(parents=True)
    pause._states_path().write_text("[1]")
    assert pause._load() == {}
    pause._states_path().write_text("{nope")
    assert pause._load() == {}


def test_effective_state_detail(proj):
    assert pause.effective_state_detail("p") == {"state": "active", "until": None}
    until = _future()
    pause.set_state("p", "l", "paused", until=until, actor="t")
    assert pause.effective_state_detail("p", "l") == {"state": "paused", "until": until}
    pause.set_state("p", None, "paused", actor="t")  # project beats loop
    det = pause.effective_state_detail("p", "l")
    assert det["state"] == "paused" and det["until"] is None


def _write_q(projects_dir, tmp_path):
    root = tmp_path / "qroot"
    root.mkdir()
    (projects_dir / "q.fabrikant.yaml").write_text(
        f'name: q\nroot: {root}\nloops:\n  m:\n    triggers: []\n    steps:\n      - {{"type": "shell", "cmd": "true"}}\n'
    )


def test_list_shows_paused_project_and_loop(proj, projects_dir, tmp_path, capsys):
    _write_q(projects_dir, tmp_path)
    until = _future()
    proj_until = _future(h=2)
    pause.set_state("q", None, "paused", until=proj_until, actor="t")  # project paused until tomorrow
    pause.set_state("q", "m", "disabled", actor="t")  # loop deactivation hidden by the project
    pause.set_state("p", "l", "paused", until=until, actor="t")
    capsys.readouterr()  # audit lines of the set_state calls
    cli.main(["list"])
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("● q") and f"⏸ paused (until {proj_until})" in line for line in lines)  # paused project
    assert any(f"⏸ paused (until {until})" in line for line in lines)  # paused loop with resume time
    m = next(line for line in lines if line.startswith("    - m"))
    assert "⏸ paused (until " + proj_until + ")" in m  # inherited from the project
    assert "(own: disabled)" in m  # loop's own state beside the inherited one


def test_list_shows_loop_own_until_under_paused_project(proj, projects_dir, tmp_path, capsys):
    """A loop paused longer than its project keeps its own resume time visible."""
    _write_q(projects_dir, tmp_path)
    proj_until = _future()
    loop_until = _future(h=2)
    pause.set_state("q", None, "paused", until=proj_until, actor="t")
    pause.set_state("q", "m", "paused", until=loop_until, actor="t")
    capsys.readouterr()  # audit lines of the set_state calls
    cli.main(["list"])
    m = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("    - m"))
    assert f"⏸ paused (until {proj_until})" in m  # effective: project beats loop
    assert f"(own: paused until {loop_until})" in m  # loop's own resume time stays visible


def test_list_json_carries_state(proj, projects_dir, tmp_path, capsys):
    _write_q(projects_dir, tmp_path)
    until = _future()
    pause.set_state("q", None, "paused", actor="t")
    pause.set_state("q", "m", "disabled", actor="t")
    pause.set_state("p", "l", "paused", until=until, actor="t")
    capsys.readouterr()  # audit lines of the set_state calls
    cli.main(["list", "--json"])
    data = json.loads(capsys.readouterr().out)
    by_name = {p["name"]: p for p in data["projects"]}
    assert by_name["q"]["state"] == "paused"
    qloop = by_name["q"]["loops"][0]
    assert qloop["state"] == "paused"  # inherited from the project
    assert qloop["own_state"] == "disabled" and qloop["own_until"] is None  # loop's own state
    assert by_name["p"]["state"] == "active"
    loop = by_name["p"]["loops"][0]
    assert loop["state"] == "paused" and loop["until"] == until
    assert loop["own_state"] == "paused" and loop["own_until"] == until  # no project override: same


def test_list_json_parseable_despite_retry_cron_warning(proj, projects_dir, tmp_path, capsys, caplog, monkeypatch):
    """Retry/cron warning while loading the specs goes via logging (stderr) — stdout of `list --json` stays pure JSON."""
    (projects_dir / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {tmp_path / 'root'}\n"
        'retry: {max: 3, backoff: ["25m"]}\n'
        "loops:\n"
        "  l:\n"
        "    triggers:\n"
        '      - {type: cron, cron: "0 * * * *"}\n'
        "    steps:\n"
        '      - {type: shell, cmd: "true"}\n'
    )
    monkeypatch.setattr(specs, "_logged_retry_warnings", set())
    with caplog.at_level(logging.WARNING, logger="fabrikant.specs"):
        cli.main(["list", "--json"])
    out = capsys.readouterr().out
    assert json.loads(out)["projects"][0]["name"] == "p"  # stdout: pure JSON
    assert any("Ticks werden übersprungen" in r.getMessage() for r in caplog.records)  # warning via logging


def test_scheduler_start_scan_failure_does_not_raise(proj, monkeypatch, logs):
    """Transient load errors at start: report, don't raise — the scheduler thread must keep running."""

    def boom():
        raise OSError("transient")

    monkeypatch.setattr(scheduler, "load_projects", boom)
    Scheduler()._log_paused_loops()  # must not raise
    assert "loop" in logs().lower()  # error message (language-independent)


def test_scheduler_start_unexpected_scan_error_does_not_raise(proj, monkeypatch, logs):
    """A broken spec entry (not a mapping) is reported, not raised — the whole scan is guarded."""
    monkeypatch.setattr(scheduler, "load_projects", lambda: {"p": object()})
    Scheduler()._log_paused_loops()  # must not raise
    assert "loop" in logs().lower()  # error message (language-independent)


def test_scheduler_start_per_loop_error_does_not_stop_scan(proj, monkeypatch, logs):
    """A per-loop state error (e.g. RecursionError from a malformed run-state file) is reported, not raised."""

    def boom(name, lname):
        raise RecursionError("nested run-states.json")

    monkeypatch.setattr(pause, "trigger_blocked", boom)
    Scheduler()._log_paused_loops()  # must not raise
    assert "loop" in logs().lower()  # error message (language-independent)


def test_scheduler_start_logs_paused_loop(proj, logs):
    pause.set_state("p", "l", "paused", until=_future(), actor="t")
    logs()  # audit lines
    Scheduler()._log_paused_loops()
    out = logs()
    assert "p/l" in out and "paused" in out  # language-independent (FABRIKANT_LANG)
    pause.set_state("p", "l", "active", actor="t")
    logs()
    Scheduler()._log_paused_loops()
    assert logs() == ""  # active loops are not logged


def test_scheduler_skips_paused(proj, monkeypatch):
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    s = Scheduler.__new__(Scheduler)
    s.__init__()
    pause.set_state("p", "l", "paused", actor="t")
    s.tick()
    assert fired == []
    pause.set_state("p", "l", "active", actor="t")
    s.tick()
    assert fired == ["cron"]


def test_scheduler_skips_when_project_disabled(proj, monkeypatch):
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    s = Scheduler()
    pause.set_state("p", None, "disabled", actor="t")
    s.tick()
    assert fired == []


def test_scheduler_resumes_after_until(proj, monkeypatch):
    fired = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: fired.append(t))
    pause.set_state("p", None, "paused", until=_future(), actor="t")
    _rewrite_until("p", (config.utcnow() - timedelta(seconds=1)).isoformat())
    Scheduler().tick()
    assert fired == ["cron"]


def test_chat_commands(proj):
    assert "✔" in chat._chat("pause p l")
    assert pause.effective_state("p", "l") == "paused"
    assert "✔" in chat._chat("disable p")
    assert pause.effective_state("p", "l") == "disabled"
    assert chat._chat("lauf p l").startswith("⊘")
    assert "✔" in chat._chat("resume p")
    assert chat._chat("pause nope").startswith("✖")
    assert chat._chat_set_state(["pause"]).startswith("Format")


def test_chat_run_blocked_when_disabled(proj):
    pause.set_state("p", "l", "disabled", actor="t")
    assert chat._chat("lauf p l").startswith("⊘")


def test_cli_state_and_run_block(proj, capsys):
    cli.main(["pause", "p", "l", "--until", _future()])
    assert pause.get_state("p", "l")["state"] == "paused"
    cli.main(["resume", "p", "l"])
    assert pause.get_state("p", "l")["state"] == "active"
    cli.main(["disable", "p"])
    with pytest.raises(SystemExit) as e:
        cli.main(["run", "p", "l"])
    assert e.value.code == 1
    with pytest.raises(SystemExit):
        cli.main(["pause", "nope"])
    assert "deaktiviert" in capsys.readouterr().out


@pytest.mark.parametrize("until", [123, "broken", ["x"]])
def test_corrupt_until_stays_paused(proj, until):
    pause._states_path().parent.mkdir(parents=True)
    pause._states_path().write_text(json.dumps({"p": {"state": "paused", "until": until}}))
    assert pause.resume_expired() == []
    assert pause.get_state("p")["state"] == "paused"


def test_legacy_files_imported_once_into_store(proj):
    """Pre-store state/audit files: imported on first use, renamed aside, not re-imported."""
    pause._states_path().parent.mkdir(parents=True)
    pause._states_path().write_text(json.dumps({"p/l": {"state": "disabled"}, "p": {"state": "bogus"}, "x": "junk"}))
    pause._audit_path().write_text(
        '{"ts": "2026-01-01T00:00:00+00:00", "actor": "alice", "project": "p", "loop": "l",'
        ' "from": "active", "to": "paused", "until": null}\n'
        "not json\n"
        '{"project": "p", "from": "weird", "to": "paused"}\n'  # invalid state: skipped, not rewritten
        '{"project": "p", "from": "paused"}\n'  # missing `to`: skipped
        '{"actor": "no-project"}\n'
    )
    assert pause.get_state("p", "l")["state"] == "disabled"  # imported state wins (no store row yet)
    assert not pause._states_path().exists() and pause._states_path().with_suffix(".json.migrated").is_file()
    recs = pause.audit_entries()
    assert [(r["actor"], r["from"], r["to"]) for r in recs] == [("alice", "active", "paused")]
    assert len(pause.audit_entries()) == 1
    # Second process / failed rename: the same legacy files reappear and the
    # process-local guard is gone — the store import must not duplicate rows.
    pause._audit_path().write_bytes(pause._audit_path().with_suffix(".jsonl.migrated").read_bytes())
    pause._states_path().write_bytes(pause._states_path().with_suffix(".json.migrated").read_bytes())
    pause._imported.clear()
    assert len(pause.audit_entries()) == 1
    assert pause.get_state("p", "l")["state"] == "disabled"


def test_legacy_import_skips_empty_project_keys(proj):
    """Malformed keys ("", "/l") must not abort the import (DB CHECK) — valid entries still land."""
    pause._states_path().parent.mkdir(parents=True)
    pause._states_path().write_text(
        json.dumps({"": {"state": "paused"}, "/l": {"state": "disabled"}, "p/l": {"state": "paused"}})
    )
    assert pause.get_state("p", "l")["state"] == "paused"
    assert pause._states_path().with_suffix(".json.migrated").is_file()


def test_legacy_import_store_error_is_retried_not_skipped(proj, monkeypatch):
    """A transient store error: not marked imported, file not renamed — the next call retries."""
    from fabrikant.runstore import RunStoreError

    pause._states_path().parent.mkdir(parents=True)
    pause._states_path().write_text(json.dumps({"p/l": {"state": "paused"}}))

    def _boom(path):
        raise RunStoreError("transient DB failure")

    original = pause._import_legacy_states
    monkeypatch.setattr(pause, "_import_legacy_states", _boom)
    assert pause.get_state("p", "l")["state"] == "active"  # store (empty) stays authoritative, no raise
    assert pause._states_path().is_file() and not pause._states_path().with_suffix(".json.migrated").exists()
    monkeypatch.setattr(pause, "_import_legacy_states", original)
    assert pause.get_state("p", "l")["state"] == "paused"
    assert pause._states_path().with_suffix(".json.migrated").is_file()


def test_state_lives_in_shared_store(proj):
    """Another instance's write (direct store change) is visible — the file is no longer read."""
    from fabrikant.runstore import STORE

    pause.set_state("p", "l", "paused", actor="t")
    assert STORE.loop_states()["p/l"].state == "paused"
    STORE.loop_state_change("p", "l", "disabled", until=None, now=config.utcnow(), actor="other-instance")
    assert pause.effective_state("p", "l") == "disabled"
    assert pause.audit_entries()[-1]["actor"] == "other-instance"


def test_naive_persisted_until_is_utc(proj):
    past = (config.utcnow() - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    pause._states_path().parent.mkdir(parents=True)
    pause._states_path().write_text(json.dumps({"p": {"state": "paused", "until": past}}))
    assert pause.resume_expired() == ["p"]
