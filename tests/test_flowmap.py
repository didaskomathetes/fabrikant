"""Flow map analysis (ADR 0092): matching rules, certainty, entries/exits, plugin effects, endpoint."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from fabrikant import config
from fabrikant.flowmap import Action, Certainty, FlowEffect, Kind, Labels, Trigger, build_flow_map
from fabrikant.steps.registry import register_step, unregister_step


def _spec(**loops) -> dict:
    return {"loops": loops}


def _loop(steps=(), triggers=()) -> dict:
    return {"steps": list(steps), "triggers": list(triggers)}


def _edges(fmap) -> dict[tuple[str, str], dict]:
    return {(e["from"], e["to"]): e for e in fmap.to_dict()["edges"]}


def _ids(fmap, kind: str) -> set[str]:
    return {n["id"] for n in fmap.nodes if n["type"] == kind}


ON_READY = {"type": "on_issue", "labels": ["ready"]}


def test_create_with_known_labels_is_certain_and_suppresses_entry():
    fmap = build_flow_map(
        _spec(
            triage=_loop([{"type": "issue", "action": "create", "labels": ["ready", "bug"]}]),
            develop=_loop(triggers=[ON_READY]),
        )
    )
    edge = _edges(fmap)[("triage", "develop")]
    assert edge["certainty"] == "certain"
    assert edge["kind"] == "issue"
    assert edge["labels"] == ["ready"]
    assert "entry:develop" not in _ids(fmap, "entry")


def test_missing_required_label_gives_no_edge_and_an_entry():
    fmap = build_flow_map(
        _spec(
            triage=_loop([{"type": "issue", "action": "create", "labels": ["bug"]}]),
            develop=_loop(triggers=[ON_READY]),
        )
    )
    assert ("triage", "develop") not in _edges(fmap)
    assert _edges(fmap)[("entry:develop", "develop")]["certainty"] == "possible"


@pytest.mark.parametrize(
    "step",
    [
        {"type": "issue", "action": "create", "labels": ["{label}"]},
        {"type": "issue", "action": "create", "inherit_labels": ["ready"]},
        {"type": "issue", "action": "create", "labels": ["ready"], "only_if": {"x": ["1"]}},
    ],
    ids=["variable", "inherit", "conditional"],
)
def test_uncertain_labels_or_conditions_are_possible(step):
    fmap = build_flow_map(_spec(triage=_loop([step]), develop=_loop(triggers=[ON_READY])))
    assert _edges(fmap)[("triage", "develop")]["certainty"] == "possible"
    assert "entry:develop" in _ids(fmap, "entry")


def test_possibly_present_excluded_label_downgrades_and_keeps_entry():
    """Review finding: an exclude that is only *possible* must not yield a certain edge."""
    trig = {"type": "on_issue", "labels": ["ready"], "exclude_labels": ["needs human"]}
    fmap = build_flow_map(
        _spec(
            triage=_loop(
                [{"type": "issue", "action": "create", "labels": ["ready"], "inherit_labels": ["needs human"]}]
            ),
            develop=_loop(triggers=[trig]),
        )
    )
    assert _edges(fmap)[("triage", "develop")]["certainty"] == "possible"
    assert "entry:develop" in _ids(fmap, "entry")


def test_certainly_present_excluded_label_blocks_the_edge():
    trig = {"type": "on_issue", "labels": ["ready"], "exclude_labels": ["needs human"]}
    fmap = build_flow_map(
        _spec(
            triage=_loop([{"type": "issue", "action": "create", "labels": ["ready", "needs human"]}]),
            develop=_loop(triggers=[trig]),
        )
    )
    assert ("triage", "develop") not in _edges(fmap)


def test_label_on_trigger_item_is_possible_and_tracks_removals():
    fmap = build_flow_map(
        _spec(
            refine=_loop(
                [{"type": "issue", "action": "label", "labels": ["ready"], "remove_labels": ["draft"]}],
                [{"type": "on_issue", "labels": ["draft"]}],
            ),
            develop=_loop(triggers=[{"type": "on_issue", "labels": ["ready"], "exclude_labels": ["draft"]}]),
            drafts=_loop(triggers=[{"type": "on_issue", "labels": ["draft", "ready"]}]),
        )
    )
    edges = _edges(fmap)
    # Removed label is gone for good, but the trigger's item may carry unknown others.
    assert edges[("refine", "develop")]["certainty"] == "possible"
    assert ("refine", "drafts") in edges  # open-ended item: draft may come back via unknown labels


def test_variable_removal_turns_known_labels_into_maybe():
    labels = Labels.of(["a"]).remove(["{x}"])
    assert labels.has("a") is Certainty.POSSIBLE
    assert Labels.of(["a"]).remove(["a"]).has("a") is None


def test_issue_edit_state_changes_are_producers():
    """Review finding: `issue` `edit` (incl. state changes) produces hand-offs and exits."""
    fmap = build_flow_map(
        _spec(
            reopen=_loop(
                [
                    {"type": "issue", "action": "create", "labels": ["ready"]},
                    {"type": "issue", "action": "edit", "state": "closed"},
                    {"type": "issue", "action": "edit", "state": "open", "number": "{issue_number}"},
                    {"type": "issue", "action": "edit", "title": "x"},
                ]
            ),
            develop=_loop(triggers=[ON_READY]),
        )
    )
    edge = _edges(fmap)[("reopen", "develop")]
    assert edge["certainty"] == "certain"
    assert edge["steps"] == ["1:issue", "3:issue", "4:issue"]
    assert "exit:reopen:close" in _ids(fmap, "exit")


def test_pr_flow_merge_exit_and_closed_states():
    fmap = build_flow_map(
        _spec(
            develop=_loop([{"type": "pr", "labels": ["fabrikant"]}, {"type": "pr_merge"}], [ON_READY]),
            review=_loop(triggers=[{"type": "on_pr", "labels": ["fabrikant"]}]),
            cleanup=_loop(triggers=[{"type": "on_pr", "states": ["closed"]}]),
        )
    )
    edges = _edges(fmap)
    assert edges[("develop", "review")]["certainty"] == "certain"
    assert edges[("develop", "review")]["kind"] == "pr"
    assert edges[("develop", "cleanup")]["steps"] == ["2:pr_merge"]
    assert ("develop", "exit:develop:merge") in edges
    assert "entry:review" not in _ids(fmap, "entry")


def test_label_on_pr_number_targets_the_pr():
    fmap = build_flow_map(
        _spec(
            fix=_loop([{"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["ok"]}]),
            ship=_loop(triggers=[{"type": "on_pr", "labels": ["ok"]}]),
        )
    )
    assert _edges(fmap)[("fix", "ship")]["kind"] == "pr"


def test_gate_close_route_and_ignored_actions():
    fmap = build_flow_map(
        _spec(
            triage=_loop(
                [
                    {"type": "human_gate"},
                    {"type": "issue", "action": "list"},
                    {"type": "issue", "action": "close"},
                    {"type": "alert_route", "routes": {"bug": "hotfix", "infra": "ops"}, "fallback": "ghost"},
                    {"type": "alert_route", "routes": "bad"},
                ],
                [{"type": "on_alert"}, {"type": "on_issue"}, "junk"],
            ),
            hotfix=_loop([{"type": "alert_route", "routes": {"x": "triage"}}]),
            ops=_loop(),
            develop=_loop(triggers=[ON_READY]),
        )
    )
    edges = _edges(fmap)
    assert edges[("triage", "hotfix")]["certainty"] == "possible"
    assert edges[("hotfix", "triage")]["certainty"] == "certain"
    assert ("triage", "ghost") not in edges
    assert {"exit:triage:gate", "exit:triage:close"} <= _ids(fmap, "exit")
    assert ("triage", "develop") not in edges  # closed issue does not feed an open-issue trigger
    loop_nodes = {n["id"]: n for n in fmap.nodes if n["type"] == "loop"}
    assert loop_nodes["triage"]["triggers"] == ["on_alert", "on_issue"]


def test_duplicate_handoffs_merge_and_certain_wins():
    fmap = build_flow_map(
        _spec(
            a=_loop(
                [
                    {"type": "issue", "action": "create", "labels": ["{x}"], "name": "maybe"},
                    {"type": "issue", "action": "create", "labels": ["ready"], "name": "sure"},
                    {"type": "human_gate"},
                    {"type": "human_gate"},
                ]
            ),
            develop=_loop(triggers=[ON_READY]),
        )
    )
    edge = _edges(fmap)[("a", "develop")]
    assert edge["certainty"] == "certain"
    assert edge["steps"] == ["maybe", "sure"]
    assert sorted(n["id"] for n in fmap.nodes if n["type"] == "exit") == ["exit:a:gate"]


def test_plugin_flow_effects_and_plugins_without_effects():
    def effects(step):
        return [FlowEffect(Kind.ISSUE, Action.CREATE, Labels.of(step.get("labels") or []))]

    register_step("ticket", lambda ctx, step, emit: {"ok": True}, flow_effects=effects, replace=True)
    register_step("quiet", lambda ctx, step, emit: {"ok": True}, replace=True)
    try:
        fmap = build_flow_map(
            _spec(
                p=_loop([{"type": "ticket", "labels": ["ready"]}, {"type": "quiet"}, {"type": "unknown"}]),
                develop=_loop(triggers=[ON_READY]),
            )
        )
    finally:
        unregister_step("ticket")
        unregister_step("quiet")
    assert _edges(fmap)[("p", "develop")]["certainty"] == "certain"


def test_several_triggers_make_the_item_open_ended():
    fmap = build_flow_map(
        _spec(
            a=_loop(
                [{"type": "issue", "action": "label", "labels": ["x"]}],
                [{"type": "on_issue", "labels": ["ready"]}, {"type": "on_issue", "labels": ["other"]}],
            ),
            b=_loop(triggers=[{"type": "on_issue", "labels": ["x", "ready"]}]),
        )
    )
    assert _edges(fmap)[("a", "b")]["certainty"] == "possible"


def test_trigger_from_spec_ignores_other_types_and_defaults_states():
    assert Trigger.from_spec({"type": "cron"}) is None
    assert Trigger.from_spec({"type": "on_issue", "states": ["closed"]}).states == ("open",)
    assert Trigger.from_spec({"type": "on_pr", "states": ["closed"]}).states == ("closed",)


def test_malformed_spec_yields_empty_map():
    assert build_flow_map({"loops": "nope"}).to_dict() == {"nodes": [], "edges": []}
    fmap = build_flow_map({"loops": {"x": "junk", "y": {"steps": ["junk"], "triggers": None}}})
    assert [n["id"] for n in fmap.nodes] == ["x", "y"]


def test_labels_to_dict_is_sorted():
    assert Labels.of(["b", "a"], maybe=["c"]).to_dict() == {"known": ["a", "b"], "maybe": ["c"], "open_ended": False}


# --- endpoint ---------------------------------------------------------------------------------------------------


@pytest.fixture
def flow_url(tmp_path, monkeypatch, clean_token, live_server):
    home = tmp_path / "home"
    for sub in ("projects", "runs", "state"):
        (home / sub).mkdir(parents=True)
    (home / "projects" / "flowtest.fabrikant.yaml").write_text(
        f"name: flowtest\nroot: {home / 'projects'}\n"
        "loops:\n"
        "  triage:\n    tier: 1\n    steps:\n"
        "      - {name: mk, type: issue, action: create, repo: o/r, title: t, labels: [ready]}\n"
        "  develop:\n    tier: 1\n    triggers:\n      - {type: on_issue, repo: o/r, labels: [ready]}\n"
        "    steps:\n      - {name: s, type: shell, cmd: echo hi}\n"
    )
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    monkeypatch.setattr(config, "STATE_DIR", home / "state")
    return live_server()


def test_flow_endpoint(flow_url):
    with urllib.request.urlopen(f"{flow_url}/api/projects/flowtest/flow") as r:
        data = json.loads(r.read().decode())
    edge = next(e for e in data["edges"] if e["from"] == "triage")
    assert (edge["to"], edge["certainty"], edge["steps"]) == ("develop", "certain", ["mk"])


def test_flow_endpoint_unknown_project_404(flow_url):
    with pytest.raises(urllib.error.HTTPError) as ei:
        urllib.request.urlopen(f"{flow_url}/api/projects/ghost/flow")
    assert ei.value.code == 404
