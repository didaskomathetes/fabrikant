"""Unit tests for the planned run chain derived from a run's spec snapshot."""

from __future__ import annotations

import json

from fabrikant import config, engine
from fabrikant.run_chain import ChainStep, build_chain, chain_from_snapshot
from fabrikant.specs.snapshot import build_snapshot


def test_chain_step_to_dict():
    assert ChainStep("prepare", "git", False).to_dict() == {"name": "prepare", "type": "git", "repeat": False}
    assert ChainStep("review", "pr_review", True).to_dict() == {
        "name": "review",
        "type": "pr_review",
        "repeat": True,
    }


def test_build_chain_keeps_spec_order_and_marks_repeatable_steps():
    spec = {
        "loops": {
            "develop": {
                "steps": [
                    {"name": "prepare", "type": "git"},
                    {"name": "review", "type": "pr_review"},
                    {"name": "read-only", "type": "pr_review", "max_rounds": 0},
                    {"name": "gate", "type": "shell", "fix_round": {"max": 2, "agent": "builder"}},
                    {"name": "test", "type": "shell"},
                    {"name": "agent-with-junk", "type": "agent", "fix_round": {"max": 1}},
                ]
            }
        }
    }
    assert build_chain(spec, "develop") == [
        ChainStep("prepare", "git", False),
        ChainStep("review", "pr_review", True),
        ChainStep("read-only", "pr_review", False),
        ChainStep("gate", "shell", True),
        ChainStep("test", "shell", False),
        ChainStep("agent-with-junk", "agent", False),
    ]


def test_build_chain_treats_template_max_rounds_as_repeatable():
    spec = {
        "loops": {
            "review": {
                "steps": [
                    {"name": "default", "type": "pr_review"},
                    {"name": "template", "type": "pr_review", "max_rounds": "{rounds}"},
                    {"name": "unset", "type": "pr_review", "max_rounds": None},
                    {"name": "string-zero", "type": "pr_review", "max_rounds": "0"},
                ]
            }
        }
    }
    assert [(s.name, s.repeat) for s in build_chain(spec, "review")] == [
        ("default", True),
        ("template", True),
        ("unset", True),
        ("string-zero", False),
    ]


def test_build_chain_tolerates_missing_and_junk_data():
    assert build_chain(None, "x") == []
    assert build_chain({}, "x") == []
    assert build_chain({"loops": []}, "x") == []
    assert build_chain({"loops": {"x": {"steps": None}}}, "x") == []
    assert build_chain({"loops": {"x": {"steps": "nope"}}}, "x") == []
    assert build_chain({"loops": {"x": {"steps": [None, "junk", 42]}}}, "x") == []
    assert build_chain({"loops": {"x": {"steps": [{"type": "shell"}, {"name": "named"}]}}}, "x") == [
        ChainStep("step-1", "shell", False),
        ChainStep("named", "?", False),
    ]
    assert build_chain({"loops": {"x": {"steps": [{"name": "a", "type": "shell"}]}}}, "other") == []


def test_chain_from_snapshot_reads_the_snapshot_spec():
    spec = {
        "loops": {
            "develop": {
                "steps": [
                    {"name": "prepare", "type": "git"},
                    {"name": "review", "type": "pr_review", "max_rounds": 1},
                ]
            },
            "other": {"steps": [{"name": "ignored", "type": "shell"}]},
        }
    }
    snapshot = build_snapshot(spec)
    assert chain_from_snapshot(snapshot, "develop") == [
        {"name": "prepare", "type": "git", "repeat": False},
        {"name": "review", "type": "pr_review", "repeat": True},
    ]
    assert chain_from_snapshot({"spec": spec}, "other") == [{"name": "ignored", "type": "shell", "repeat": False}]


def test_chain_from_snapshot_tolerates_missing_and_junk_snapshots():
    assert chain_from_snapshot(None, "x") == []
    assert chain_from_snapshot({}, "x") == []
    assert chain_from_snapshot({"spec": None}, "x") == []
    assert chain_from_snapshot({"spec": "not-a-mapping"}, "x") == []
    assert chain_from_snapshot({"spec": {"loops": {}}}, "missing") == []


def test_unnamed_steps_get_the_names_the_engine_records(tmp_path, monkeypatch):
    for attr in ("PROJECTS_DIR", "RUNS_DIR", "STATE_DIR"):
        (tmp_path / attr).mkdir()
        monkeypatch.setattr(config, attr, tmp_path / attr)
    steps = [
        {"type": "shell", "cmd": "true"},
        {"type": "shell", "cmd": "true"},
        {"type": "shell", "name": "c", "cmd": "true"},
    ]
    spec = {"name": "p", "root": str(tmp_path), "loops": {"x": {"triggers": [{"type": "manual"}], "steps": steps}}}
    (tmp_path / "PROJECTS_DIR" / "p.fabrikant.yaml").write_text(json.dumps(spec))
    record = engine.run_loop("p", "x", "manual")
    assert [s["name"] for s in record["steps"]] == [s.name for s in build_chain(spec, "x")] == ["step-1", "step-2", "c"]
