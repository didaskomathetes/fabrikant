"""Resuming a paused run anchors the paused step by name, not by index (issue #67).

A run paused before spec snapshots existed falls back to the current spec. If a step before the
paused one was removed meanwhile, index-based resume skipped the paused step and every later step.
"""

from __future__ import annotations

import pytest
from helpers import approve_gate
from sqlalchemy import delete

from fabrikant.engine import run_loop
from fabrikant.failures import SetupError
from fabrikant.runs.schema import spec_snapshots
from fabrikant.runstore import STORE


def _write_spec(projects_dir, tmp_path, name: str, steps_yaml: str):
    root = tmp_path / f"root-{name}"
    root.mkdir(parents=True, exist_ok=True)
    body = "\n".join("    " + line for line in steps_yaml.strip().splitlines())
    (projects_dir / f"{name}.fabrikant.yaml").write_text(
        "\n".join([f"name: {name}", f"root: {root}", "loops:", "  s:", "    steps:", body]) + "\n"
    )


def _drop_snapshot(run_id: str) -> None:
    """Make the record look like one paused before spec snapshots were stored."""
    with STORE.write_tx() as conn:
        conn.execute(delete(spec_snapshots).where(spec_snapshots.c.run_id == run_id))


def _unnamed_steps(tmp_path, name: str, *, include_first: bool = True, gate_after: bool = False) -> str:
    parts = []
    if include_first:
        parts.append(f"- name: first\n  type: shell\n  cmd: touch {tmp_path}/{name}-first\n")
    parts.append(f"- type: shell\n  cmd: touch {tmp_path}/{name}-gated\n  approval_when:\n    label: [close]\n")
    after = f"- type: shell\n  cmd: touch {tmp_path}/{name}-after\n"
    if gate_after:
        after += "  approval_when:\n    label: [close]\n"
    parts.append(after)
    return "".join(parts)


def _steps(tmp_path, name: str, *, include_first: bool = True, include_gated: bool = True) -> str:
    parts = []
    if include_first:
        parts.append(f"- name: first\n  type: shell\n  cmd: touch {tmp_path}/{name}-first\n")
    if include_gated:
        parts.append(
            f"- name: gated\n  type: shell\n  cmd: touch {tmp_path}/{name}-gated\n"
            "  approval_when:\n    label: [close]\n"
        )
    parts.append(f"- name: after\n  type: shell\n  cmd: touch {tmp_path}/{name}-after\n")
    return "".join(parts)


def test_legacy_resume_after_removed_earlier_step_runs_paused_and_later_steps(runs_dir, projects_dir, tmp_path):
    name = "anchor_removed_before"
    _write_spec(projects_dir, tmp_path, name, _steps(tmp_path, name))
    paused = run_loop(name, "s", initial_vars={"label": "close"})
    assert paused["status"] == "needs_approval" and paused["waiting_step"] == "gated"
    _drop_snapshot(paused["id"])

    _write_spec(projects_dir, tmp_path, name, _steps(tmp_path, name, include_first=False))
    approve_gate(name, paused["id"])
    resumed = run_loop(name, "s", resume_id=paused["id"])

    assert resumed["status"] == "pass"
    assert (tmp_path / f"{name}-gated").exists()
    assert (tmp_path / f"{name}-after").exists()
    assert [(s.get("name"), s["status"]) for s in resumed["steps"]] == [
        ("first", "pass"),
        ("gated", "pass"),
        ("after", "pass"),
    ]


def test_legacy_resume_unnamed_paused_step_conflicts_when_earlier_step_removed(
    runs_dir, projects_dir, tmp_path, monkeypatch
):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    name = "anchor_unnamed_changed"
    _write_spec(projects_dir, tmp_path, name, _unnamed_steps(tmp_path, name, gate_after=True))
    paused = run_loop(name, "s", initial_vars={"label": "close"})
    assert paused["status"] == "needs_approval" and paused["waiting_step"] == "step-2"
    _drop_snapshot(paused["id"])

    _write_spec(projects_dir, tmp_path, name, _unnamed_steps(tmp_path, name, include_first=False, gate_after=True))
    approve_gate(name, paused["id"])
    with pytest.raises(SetupError) as exc:
        run_loop(name, "s", resume_id=paused["id"])

    message = str(exc.value)
    assert "Resume conflict" in message and "step-2" in message and "s" in message
    assert not (tmp_path / f"{name}-gated").exists()
    assert not (tmp_path / f"{name}-after").exists()


def test_legacy_resume_unnamed_paused_step_keeps_index_when_spec_unchanged(runs_dir, projects_dir, tmp_path):
    name = "anchor_unnamed_unchanged"
    _write_spec(projects_dir, tmp_path, name, _unnamed_steps(tmp_path, name))
    paused = run_loop(name, "s", initial_vars={"label": "close"})
    assert paused["status"] == "needs_approval" and paused["waiting_step"] == "step-2"
    _drop_snapshot(paused["id"])

    approve_gate(name, paused["id"])
    resumed = run_loop(name, "s", resume_id=paused["id"])

    assert resumed["status"] == "pass"
    assert (tmp_path / f"{name}-gated").exists()
    assert (tmp_path / f"{name}-after").exists()
    assert [(s.get("name"), s["status"]) for s in resumed["steps"]] == [
        ("first", "pass"),
        ("step-2", "pass"),
        ("step-3", "pass"),
    ]


def test_legacy_resume_fails_clearly_when_paused_step_was_removed(runs_dir, projects_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    name = "anchor_paused_gone"
    _write_spec(projects_dir, tmp_path, name, _steps(tmp_path, name))
    paused = run_loop(name, "s", initial_vars={"label": "close"})
    assert paused["status"] == "needs_approval" and paused["waiting_step"] == "gated"
    _drop_snapshot(paused["id"])

    _write_spec(projects_dir, tmp_path, name, _steps(tmp_path, name, include_gated=False))
    approve_gate(name, paused["id"])
    with pytest.raises(SetupError) as exc:
        run_loop(name, "s", resume_id=paused["id"])

    message = str(exc.value)
    assert "gated" in message
    assert "removed" in message or "no longer" in message
    assert "conflict" in message.lower()


def test_legacy_resume_without_waiting_marker_still_resumes_by_old_index(runs_dir, projects_dir, tmp_path):
    """The oldest records carry no ``waiting_step`` and no waiting step entry: index fallback stays."""
    name = "anchor_old_record"
    _write_spec(projects_dir, tmp_path, name, _steps(tmp_path, name))
    paused = run_loop(name, "s", initial_vars={"label": "close"})
    record = STORE.get_record(paused["id"], name)
    assert record is not None
    record.pop("waiting_step", None)
    _drop_snapshot(paused["id"])
    STORE._modify(name, paused["id"], lambda _current: record)

    approve_gate(name, paused["id"])
    resumed = run_loop(name, "s", resume_id=paused["id"])

    assert resumed["status"] == "pass"
    assert (tmp_path / f"{name}-gated").exists()
    assert (tmp_path / f"{name}-after").exists()


def test_legacy_resume_fails_clearly_when_paused_step_name_is_ambiguous(runs_dir, projects_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    name = "anchor_ambiguous"
    _write_spec(projects_dir, tmp_path, name, _steps(tmp_path, name))
    paused = run_loop(name, "s", initial_vars={"label": "close"})
    _drop_snapshot(paused["id"])

    _write_spec(
        projects_dir,
        tmp_path,
        name,
        "- name: gated\n  type: shell\n  cmd: 'true'\n- name: gated\n  type: shell\n  cmd: 'true'\n",
    )
    approve_gate(name, paused["id"])
    with pytest.raises(SetupError, match="Resume conflict.*gated.*more than once"):
        run_loop(name, "s", resume_id=paused["id"])


def test_legacy_resume_keeps_earlier_tolerated_failure_after_step_removed(runs_dir, projects_dir, tmp_path):
    name = "anchor_kept_failure"
    _write_spec(
        projects_dir,
        tmp_path,
        name,
        "- name: red\n  type: shell\n  cmd: 'exit 1'\n  gate: false\n"
        "- name: gated\n  type: shell\n  cmd: 'true'\n  approval_when:\n    label: [close]\n",
    )
    paused = run_loop(name, "s", initial_vars={"label": "close"})
    assert paused["status"] == "needs_approval"
    _drop_snapshot(paused["id"])

    _write_spec(
        projects_dir,
        tmp_path,
        name,
        "- name: gated\n  type: shell\n  cmd: 'true'\n  approval_when:\n    label: [close]\n",
    )
    approve_gate(name, paused["id"])
    resumed = run_loop(name, "s", resume_id=paused["id"])
    assert resumed["status"] == "fail"
    assert [(s.get("name"), s["status"]) for s in resumed["steps"]] == [
        ("red", "fail"),
        ("gated", "pass"),
    ]


def test_legacy_resume_keeps_tolerated_failure_across_two_gates(runs_dir, projects_dir, tmp_path):
    name = "anchor_two_gates"
    _write_spec(
        projects_dir,
        tmp_path,
        name,
        "- name: a\n  type: shell\n  cmd: 'true'\n"
        "- name: g1\n  type: shell\n  cmd: 'exit 1'\n  gate: false\n"
        "  approval_when:\n    label: [close]\n"
        "- name: b\n  type: shell\n  cmd: 'true'\n"
        "- name: g2\n  type: shell\n  cmd: 'true'\n  approval_when:\n    label: [close]\n",
    )
    paused = run_loop(name, "s", initial_vars={"label": "close"})
    assert paused["status"] == "needs_approval" and paused["waiting_step"] == "g1"
    _drop_snapshot(paused["id"])

    _write_spec(
        projects_dir,
        tmp_path,
        name,
        "- name: g1\n  type: shell\n  cmd: 'exit 1'\n  gate: false\n"
        "  approval_when:\n    label: [close]\n"
        "- name: b\n  type: shell\n  cmd: 'true'\n"
        "- name: g2\n  type: shell\n  cmd: 'true'\n  approval_when:\n    label: [close]\n",
    )
    approve_gate(name, paused["id"])
    first_resume = run_loop(name, "s", resume_id=paused["id"])
    assert first_resume["status"] == "needs_approval" and first_resume["waiting_step"] == "g2"

    approve_gate(name, paused["id"])
    final = run_loop(name, "s", resume_id=paused["id"])
    assert final["status"] == "fail"
    assert [(s.get("name"), s["status"]) for s in final["steps"]] == [
        ("a", "pass"),
        ("g1", "fail"),
        ("b", "pass"),
        ("g2", "pass"),
    ]


def test_resume_anchor_helpers_fall_back_without_a_recorded_paused_step():
    from fabrikant import engine_setup

    record = {"steps": [{"name": "done", "status": "pass"}]}
    assert engine_setup._paused_step_name(record, 0) == ""
    assert engine_setup._anchor_resume_index({"steps": [{"name": "done"}]}, record, 0, "s") == 0
    assert engine_setup._paused_step_name({"waiting_step": "gated", "steps": []}, 0) == "gated"
