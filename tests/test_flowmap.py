"""Flow map (ADR 0092): producers, consumers, label analysis, exits, memories."""

from __future__ import annotations

from typing import Any, cast

import pytest

from fabrikant import config, flowmap
from fabrikant.flowmap import Certainty, EdgeKind, Effect, EffectOp, ItemKind, MemoryLink, NodeKind
from fabrikant.memory.model import MemoryContent, MemoryVersion, ScopeBinding
from fabrikant.runmodel import MemoryStatus
from fabrikant.steps import registry

REPO = "o/r"


def _spec(**loops: object) -> dict[str, Any]:
    return {"name": "p", "github": REPO, "loops": loops}


def _issue_loop(labels=None, exclude=None, steps=None) -> dict:
    trig: dict[str, Any] = {"type": "on_issue"}
    if labels is not None:
        trig["labels"] = labels
    if exclude is not None:
        trig["exclude_labels"] = exclude
    return {"triggers": [trig], "steps": steps or []}


def _pr_loop(labels=None, states=None, steps=None, exclude=None) -> dict:
    trig: dict[str, Any] = {"type": "on_pr"}
    if labels is not None:
        trig["labels"] = labels
    if states is not None:
        trig["states"] = states
    if exclude is not None:
        trig["exclude_labels"] = exclude
    return {"triggers": [trig], "steps": steps or []}


def _manual(*steps: dict) -> dict:
    return {"triggers": [{"type": "manual"}], "steps": list(steps)}


def _handoffs(fmap: flowmap.FlowMap) -> dict[tuple[str, str], str]:
    """``(producer, consumer) → certainty`` of the hand-off edges (the surest wins)."""
    out: dict[tuple[str, str], str] = {}
    for e in fmap.edges:
        if e.kind is EdgeKind.HANDOFF:
            key = (e.source.removeprefix("loop:"), e.target.removeprefix("loop:"))
            if out.get(key) != Certainty.CERTAIN.value:
                out[key] = e.certainty.value
    return out


# ---------------------------------------------------------------- hand-offs


def test_labelling_the_started_issue_hands_it_on_for_certain():
    fmap = flowmap.build_flow_map(
        _spec(
            refine=_issue_loop(["triage"], steps=[{"type": "issue", "action": "label", "labels": ["ready"]}]),
            develop=_issue_loop(["triage", "ready"]),
        )
    )
    assert _handoffs(fmap) == {("refine", "develop"): "certain"}


def test_a_label_without_the_other_required_ones_is_only_possible():
    fmap = flowmap.build_flow_map(
        _spec(
            label=_manual({"type": "issue", "action": "label", "number": "7", "labels": ["ready"]}),
            develop=_issue_loop(["ready", "backend"]),
        )
    )
    assert _handoffs(fmap) == {("label", "develop"): "possible"}


def test_a_created_issue_has_exactly_its_labels():
    fmap = flowmap.build_flow_map(
        _spec(
            sweep=_manual({"type": "issue", "action": "create", "title": "t", "labels": "fabrikant, refactor"}),
            refine=_issue_loop(["fabrikant"]),
            develop=_issue_loop(["ready"]),
            anyissue=_issue_loop(),
        )
    )
    assert _handoffs(fmap) == {("sweep", "refine"): "certain", ("sweep", "anyissue"): "certain"}


def test_inherited_labels_make_a_created_issue_possibly_match():
    fmap = flowmap.build_flow_map(
        _spec(
            split=_manual({"type": "issue", "action": "create", "labels": ["x"], "inherit_labels": ["p0"]}),
            urgent=_issue_loop(["x", "p0"]),
        )
    )
    assert _handoffs(fmap) == {("split", "urgent"): "possible"}


def test_a_label_from_a_runtime_variable_is_possible_but_does_not_restart_matching_loops():
    fmap = flowmap.build_flow_map(
        _spec(
            refine=_issue_loop(["fabrikant"], steps=[{"type": "issue", "action": "label", "labels": ["{label}"]}]),
            develop=_issue_loop(["fabrikant", "ready"]),
        )
    )
    assert _handoffs(fmap) == {("refine", "develop"): "possible"}


def test_excluded_and_removed_labels():
    fmap = flowmap.build_flow_map(
        _spec(
            block=_issue_loop(["a"], steps=[{"type": "issue", "action": "label", "labels": ["b", "hold"]}]),
            unblock=_issue_loop(["a", "b"], steps=[{"type": "issue", "action": "label", "remove_labels": ["hold"]}]),
            develop=_issue_loop(["a", "b"], exclude=["hold"]),
        )
    )
    edges = _handoffs(fmap)
    assert ("block", "develop") not in edges  # it carries `hold`
    assert edges[("unblock", "develop")] == "certain"  # taking `hold` away is the hand-off


def test_an_excluded_label_that_may_be_there_is_never_certain():
    # The started issue is not complete: it may carry `hold` among the labels the step does not name,
    # so the trigger might not fire — the edge is possible, and the external entry stays visible.
    fmap = flowmap.build_flow_map(
        _spec(
            refine=_issue_loop(["a"], steps=[{"type": "issue", "action": "label", "labels": ["ready"]}]),
            develop=_issue_loop(["a", "ready"], exclude=["hold"]),
        )
    )
    assert _handoffs(fmap) == {("refine", "develop"): "possible"}
    assert "external:develop:0" in fmap.nodes


def test_a_complete_item_cannot_carry_an_unnamed_excluded_label():
    # The loop created the issue: its label set is complete, `hold` is not in it, the hand-off is certain.
    fmap = flowmap.build_flow_map(
        _spec(
            mk=_manual({"type": "issue", "action": "create", "labels": ["a", "ready"]}),
            develop=_issue_loop(["a", "ready"], exclude=["hold"]),
        )
    )
    assert _handoffs(fmap) == {("mk", "develop"): "certain"}
    assert "external:develop:0" not in fmap.nodes


def test_an_inherited_excluded_label_downgrades_the_edge():
    # `hold` arrives via inherit_labels: the created item may carry it, so the feed is only possible.
    fmap = flowmap.build_flow_map(
        _spec(
            mk=_manual({"type": "issue", "action": "create", "labels": ["ready"], "inherit_labels": ["hold"]}),
            develop=_issue_loop(["ready"], exclude=["hold"]),
        )
    )
    assert _handoffs(fmap) == {("mk", "develop"): "possible"}
    assert "external:develop:0" in fmap.nodes


def test_trigger_exclusions_are_known_absent_on_the_started_item():
    # Round-5 review nit 1: labels every trigger of the kind excludes are surely absent on the item the
    # loop started for — a later label step stays certain towards a consumer excluding one of them, and no
    # spurious external entry stays visible.
    fmap = flowmap.build_flow_map(
        _spec(
            refine=_issue_loop(
                ["a"], exclude=["hold"], steps=[{"type": "issue", "action": "label", "labels": ["ready"]}]
            ),
            develop=_issue_loop(["a", "ready"], exclude=["hold"]),
        )
    )
    assert _handoffs(fmap) == {("refine", "develop"): "certain"}
    assert "external:develop:0" not in fmap.nodes


def test_an_inherited_label_from_a_runtime_variable_is_not_complete():
    # inherit_labels: "{labels}" is a runtime variable — the created item may carry any label, `hold` included.
    fmap = flowmap.build_flow_map(
        _spec(
            mk=_manual({"type": "issue", "action": "create", "labels": ["ready"], "inherit_labels": ["{labels}"]}),
            develop=_issue_loop(["ready"], exclude=["hold"]),
        )
    )
    assert _handoffs(fmap) == {("mk", "develop"): "possible"}


def test_a_runtime_variable_label_never_makes_an_excluded_hand_off_certain():
    fmap = flowmap.build_flow_map(
        _spec(
            mk=_manual({"type": "issue", "action": "label", "number": "3", "labels": ["{label}"]}),
            develop=_issue_loop(["a"], exclude=["hold"]),
        )
    )
    assert _handoffs(fmap) == {("mk", "develop"): "possible"}


def test_a_placeholder_in_remove_labels_never_makes_a_certain_hand_off():
    # The handler substitutes placeholders in the remove list too (steps/issue.py `_labels`):
    # "{label}" may take the required `ready` away at runtime, so the hand-off is only possible,
    # and the placeholder is neither a literal removal nor something surely gone.
    fmap = flowmap.build_flow_map(
        _spec(
            refine=_issue_loop(
                ["ready"], steps=[{"type": "issue", "action": "label", "labels": ["x"], "remove_labels": ["{label}"]}]
            ),
            develop=_issue_loop(["ready", "x"]),
        )
    )
    assert _handoffs(fmap) == {("refine", "develop"): "possible"}
    assert "external:develop:0" in fmap.nodes
    handoff = next(e.handoff for e in fmap.edges if e.kind is EdgeKind.HANDOFF)
    assert handoff is not None
    assert handoff.removed == frozenset() and "{label}" not in handoff.removed_ever and handoff.wildcard


def test_a_label_removed_in_an_earlier_step_stays_gone():
    # Step 1 removes `hold`, step 2 adds `ready`: at step 2 the excluded `hold` is surely gone (the removal
    # is remembered across the loop's steps), so the hand-off is certain again.
    fmap = flowmap.build_flow_map(
        _spec(
            tidy=_issue_loop(
                ["a"],
                steps=[
                    {"type": "issue", "action": "label", "remove_labels": ["hold"]},
                    {"type": "issue", "action": "label", "labels": ["ready"]},
                ],
            ),
            develop=_issue_loop(["a", "ready"], exclude=["hold"]),
        )
    )
    assert _handoffs(fmap) == {("tidy", "develop"): "certain"}
    assert "external:develop:0" not in fmap.nodes


def test_a_missing_label_removed_in_an_earlier_step_is_not_reachable():
    # Step 1 removes `hold`, step 2 adds `ready`: `hold` is surely absent, so it cannot be carried from
    # elsewhere towards a consumer requiring both — no edge, not even a possible one.
    fmap = flowmap.build_flow_map(
        _spec(
            tidy=_issue_loop(
                ["x"],
                steps=[
                    {"type": "issue", "action": "label", "remove_labels": ["hold"]},
                    {"type": "issue", "action": "label", "labels": ["ready"]},
                ],
            ),
            develop=_issue_loop(["ready", "hold"]),
        )
    )
    assert ("tidy", "develop") not in _handoffs(fmap)
    assert "external:develop:0" in fmap.nodes


def test_a_missing_label_the_trigger_excludes_is_not_reachable():
    # The started item surely never carried `hold` (every trigger excludes it, seeded as gone): adding
    # `ready` cannot make a consumer requiring `hold` fire.
    fmap = flowmap.build_flow_map(
        _spec(
            tidy=_issue_loop(
                ["x"], exclude=["hold"], steps=[{"type": "issue", "action": "label", "labels": ["ready"]}]
            ),
            develop=_issue_loop(["ready", "hold"]),
        )
    )
    assert ("tidy", "develop") not in _handoffs(fmap)


def test_a_label_added_and_removed_by_the_same_step_is_not_a_hand_off():
    # The handler adds first and removes afterwards, so `a` in both lists ends up removed: the step
    # guarantees `a` is absent afterwards and must not feed a consumer requiring it.
    fmap = flowmap.build_flow_map(
        _spec(
            tidy=_issue_loop(
                ["x"],
                steps=[{"type": "issue", "action": "label", "labels": ["a"], "remove_labels": ["a"]}],
            ),
            develop=_issue_loop(["a"]),
        )
    )
    assert ("tidy", "develop") not in _handoffs(fmap)


def test_an_added_wildcard_may_replace_a_label_removed_earlier():
    # Surely absent unless re-placed: a `"{label}"` entry may substitute to the removed label itself,
    # so the hand-off stays possible (one wildcard, one such label).
    fmap = flowmap.build_flow_map(
        _spec(
            tidy=_issue_loop(
                ["x"],
                steps=[
                    {"type": "issue", "action": "label", "remove_labels": ["hold"]},
                    {"type": "issue", "action": "label", "labels": ["{label}"]},
                ],
            ),
            develop=_issue_loop(["hold"]),
        )
    )
    assert _handoffs(fmap).get(("tidy", "develop")) == "possible"


def test_reopening_a_pr_feeds_an_open_pr_consumer():
    # A manual loop's item is one the loop did not start or create: its state is unknown to the loop, so
    # reopening it is a state change of the step (the item may have been closed) and the open-PR consumer
    # gets a possible edge — the reopen names no labels, so the required `dev` is only possibly there.
    fmap = flowmap.build_flow_map(
        _spec(
            reopen=_manual({"type": "issue", "action": "edit", "number": "{pr_number}", "state": "open"}),
            review=_pr_loop(["dev"]),
        )
    )
    assert _handoffs(fmap) == {("reopen", "review"): "possible"}


def test_reopening_an_item_already_open_changes_nothing():
    # The state-change rule: a step must change the state itself to be concrete. A loop started for open
    # items (an on_issue trigger sees open issues only) tracks its issue as open; reopening it sets the
    # state it already is in — no visible change, no edge, even for an open-state consumer of the same
    # item. (A closed-seeded loop's reopen does change the state and still feeds open consumers.)
    fmap = flowmap.build_flow_map(
        _spec(
            keeper=_issue_loop(
                ["dev"],
                steps=[{"type": "issue", "action": "edit", "number": "{issue_number}", "state": "open"}],
            ),
            watcher=_issue_loop(["dev"]),
        )
    )
    assert [e for e in fmap.edges if e.kind is EdgeKind.HANDOFF] == []


def test_steps_after_create_label_the_created_issue_and_emit_keeps_the_started_one():
    fmap = flowmap.build_flow_map(
        _spec(
            a=_issue_loop(
                ["src"],
                steps=[
                    {"type": "issue", "action": "create", "labels": ["dep"], "emit": "dep_number"},
                    {"type": "issue", "action": "label", "labels": ["go"]},
                    {"type": "issue", "action": "label", "number": "{dep_number}", "labels": ["dep-go"]},
                ],
            ),
            src_go=_issue_loop(["src", "go"]),
            dep_go=_issue_loop(["dep", "dep-go"]),
        )
    )
    edges = _handoffs(fmap)
    assert edges[("a", "src_go")] == "certain"
    assert edges[("a", "dep_go")] == "certain"


def test_other_repository_and_kind_do_not_match():
    fmap = flowmap.build_flow_map(
        _spec(
            mk=_manual({"type": "issue", "action": "create", "repo": "x/y", "labels": ["a"]}),
            other=_issue_loop(["a"]),
            prs=_pr_loop(["a"]),
        )
    )
    assert _handoffs(fmap) == {}


def test_pr_labels_merge_and_closed_state():
    fmap = flowmap.build_flow_map(
        _spec(
            develop=_manual({"type": "pr", "labels": ["dev"]}),
            review=_pr_loop(["dev"]),
            other=_pr_loop(["fabrikant"]),
            approve=_pr_loop(["dev"], steps=[{"type": "pr_merge", "approval": True}]),
            after_merge=_pr_loop(["dev"], states=["closed"]),
        )
    )
    edges = _handoffs(fmap)
    # The pr step reuses an open PR of the same head and may leave other labels on it:
    # the hand-off is incomplete, so it downgrades only when the consumer excludes a label we cannot rule out.
    assert edges[("develop", "review")] == "certain"  # no exclude: `dev` is surely there
    assert ("develop", "other") not in edges  # `fabrikant` is not added by the step and no exclude makes it certain
    assert edges[("approve", "after_merge")] == "certain"
    assert ("develop", "after_merge") not in edges  # an open PR does not start a closed-only trigger
    kinds = {(e.source, e.target, e.kind) for e in fmap.edges}
    assert ("loop:approve", flowmap.MERGED_NODE, EdgeKind.MERGE) in kinds
    assert ("loop:approve", flowmap.HUMAN_NODE, EdgeKind.GATE) in kinds


def test_a_reused_pr_may_carry_an_excluded_label():
    # The pr step reuses an open PR of the same head and only adds labels (steps/pr.py duplicate-check):
    # the reused PR may carry an excluded label, so the edge downgrades to possible and the consumer keeps
    # its external entry (false-certain edges suppress the entry, decision 3).
    fmap = flowmap.build_flow_map(
        _spec(
            develop=_manual({"type": "pr", "labels": ["dev"]}),
            review=_pr_loop(["dev"], exclude=["hold"]),
        )
    )
    assert _handoffs(fmap) == {("develop", "review"): "possible"}
    assert "external:review:0" in fmap.nodes


def test_labelling_the_runs_pr_and_closing_issues():
    fmap = flowmap.build_flow_map(
        _spec(
            gate=_pr_loop(
                ["a"], steps=[{"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["ok"]}]
            ),
            merge=_pr_loop(["a", "ok"]),
            close=_issue_loop(["x"], steps=[{"type": "issue", "action": "close"}]),
            listen=_issue_loop(["x"]),
        )
    )
    edges = _handoffs(fmap)
    assert edges[("gate", "merge")] == "certain"
    assert ("close", "listen") not in edges  # on_issue sees open issues only


def test_alert_routes_and_unknown_targets():
    fmap = flowmap.build_flow_map(
        _spec(
            triage=_manual(
                {"type": "alert_route", "routes": {"db": "hotfix", "net": "none", "x": "gone"}, "fallback": "hotfix"}
            ),
            hotfix=_manual(),
        )
    )
    routes = [(e.target, e.label) for e in fmap.edges if e.kind is EdgeKind.ROUTE]
    assert routes == [("loop:hotfix", "db"), ("loop:hotfix", "*")]


# ---------------------------------------------------------------- entries, exits, nodes


def test_entries_and_external_feeds():
    fmap = flowmap.build_flow_map(
        _spec(
            nightly={"triggers": [{"type": "cron", "cron": "0 6 * * *"}], "steps": [{"type": "escalation"}]},
            review=_pr_loop(["fabrikant"]),
        )
    )
    entry = fmap.nodes["entry:nightly:0"]
    assert entry.kind is NodeKind.ENTRY and entry.detail["trigger"] == {"type": "cron", "cron": "0 6 * * *"}
    ext = fmap.nodes["external:review:0"]
    assert ext.kind is NodeKind.EXTERNAL and ext.detail["labels"] == ["fabrikant"]
    assert flowmap.HUMAN_NODE in fmap.nodes and flowmap.MERGED_NODE not in fmap.nodes


def test_a_possible_feed_still_gets_an_external_entry_a_certain_one_none():
    fmap = flowmap.build_flow_map(
        _spec(
            mk=_manual({"type": "issue", "action": "create", "labels": ["a"]}),
            certain=_issue_loop(["a"]),
            possibly=_issue_loop(["b", "c"]),
            lab=_manual({"type": "issue", "action": "label", "number": "3", "labels": ["b"]}),
        )
    )
    assert "external:certain:0" not in fmap.nodes
    assert "external:possibly:0" in fmap.nodes


def test_loop_node_detail_and_serialisation():
    fmap = flowmap.build_flow_map(
        _spec(
            refine={
                "description": "refine issues",
                "triggers": [{"type": "on_issue", "labels": ["a"]}],
                "steps": [
                    {"type": "shell", "name": "s", "cmd": "x"},
                    {"type": "issue", "action": "label", "labels": ["b"]},
                    "junk",
                ],
            },
            dev=_issue_loop(["a", "b"]),
        )
    )
    data = fmap.to_dict()
    node = next(n for n in data["nodes"] if n["id"] == "loop:refine")
    assert node["description"] == "refine issues"
    assert node["triggers"] == [{"type": "on_issue", "labels": ["a"]}]
    assert [s["type"] for s in node["steps"]] == ["shell", "issue"]
    assert node["steps"][1]["handoffs"][0] == {
        "item": "issue",
        "state": "open",
        "new": False,
        "labels": ["a", "b"],
        "maybe": [],
        "added": ["b"],
        "removed": [],
        "wildcard": False,
        "state_changed": False,
        "state_unknown": False,
    }
    edge = next(e for e in data["edges"] if e["kind"] == "handoff")
    assert edge["id"] == "refine#1->dev@0" and edge["step"] == 1 and edge["trigger"] == 0


def test_trigger_summaries_carry_label_fields_as_lists():
    # The frontend spreads `labels` and joins `labels`/`exclude_labels`; like `consumers_of`,
    # the summary normalizes them via `_labels` (a comma string or a scalar counts as one field).
    fmap = flowmap.build_flow_map(_spec(l=_pr_loop(labels="dev, ready", exclude="hold", states="closed")))
    node = next(n for n in fmap.to_dict()["nodes"] if n["id"] == "loop:l")
    assert node["triggers"] == [
        {"type": "on_pr", "labels": ["dev", "ready"], "exclude_labels": ["hold"], "states": ["closed"]}
    ]


def test_pr_step_labels_survive_as_a_string_like_the_flow_map_shows_them():
    """Issue #1071: the flow map labels for a pr step equal what the step sets for a comma string or scalar."""
    assert flowmap._labels("bug,p1") == ("bug", "p1")
    assert flowmap._labels(42) == ("42",)
    assert flowmap._labels([" bug ", "p1", "bug", ""]) == ("bug", "p1")


def test_several_triggers_of_a_kind_know_only_their_common_labels():
    loop = {
        "triggers": [{"type": "on_issue", "labels": ["a", "x"]}, {"type": "on_issue", "labels": ["a"]}],
        "steps": [{"type": "issue", "action": "label", "labels": ["go"]}],
    }
    fmap = flowmap.build_flow_map(_spec(both=loop, need_x=_issue_loop(["x", "go"]), need_a=_issue_loop(["a", "go"])))
    edges = _handoffs(fmap)
    assert edges[("both", "need_a")] == "certain"
    assert edges[("both", "need_x")] == "possible"


def test_a_multi_trigger_loop_may_carry_a_consumer_excluded_label():
    # The loop started for one of its two triggers, so `x` may be on the item: a consumer excluding `x`
    # gets a possible edge, not a certain one (variant trigger labels stay in the picture).
    loop = {
        "triggers": [{"type": "on_issue", "labels": ["a", "x"]}, {"type": "on_issue", "labels": ["a"]}],
        "steps": [{"type": "issue", "action": "label", "labels": ["go"]}],
    }
    fmap = flowmap.build_flow_map(_spec(both=loop, blocked=_issue_loop(["a", "go"], exclude=["x"])))
    edges = _handoffs(fmap)
    assert edges[("both", "blocked")] == "possible"
    # Round-9 review point 2: the step adds `go`, which neither of the loop's own triggers filters on —
    # it changes nothing they look at, so no self-edge is emitted (the old `maybe` term re-emitted the
    # variant label through any later step). The first trigger ([a, x]) keeps its external entry node
    # instead (decision 3): `x` may be on the item, and nothing in this project feeds it for certain.
    assert ("both", "both") not in edges
    assert "external:both:0" in fmap.nodes


def test_empty_and_malformed_specs():
    assert flowmap.build_flow_map({}).to_dict() == {"project": "", "nodes": [], "edges": []}
    # A non-mapping loops value (a list, a string) is junk like a junk loop: skipped, not an AttributeError.
    assert flowmap.build_flow_map({"name": "p", "loops": ["junk"]}).to_dict()["nodes"] == []
    assert flowmap.build_flow_map({"name": "p", "loops": "not-a-mapping"}).to_dict()["nodes"] == []
    fmap = flowmap.build_flow_map(_spec(bad="not a loop", ok={"steps": None, "triggers": None}))
    assert list(fmap.nodes) == ["loop:ok"]
    # A junk trigger is skipped like a junk loop or step — it must not turn the viewer route into a 500.
    fmap = flowmap.build_flow_map(
        _spec(mixed={"triggers": ["junk", {"type": "on_issue", "labels": ["a"]}], "steps": []})
    )
    assert "loop:mixed" in fmap.nodes
    assert fmap.nodes["loop:mixed"].detail["triggers"] == [{"type": "on_issue", "labels": ["a"]}]
    # Round-11 review point 1: a junk CONTAINER is junk like a junk entry — `triggers: 42` / `steps: 42`
    # are skipped, not a TypeError that would turn the viewer route into a 500.
    fmap = flowmap.build_flow_map(_spec(junk={"triggers": 42, "steps": 42}))
    assert list(fmap.nodes) == ["loop:junk"]
    assert fmap.nodes["loop:junk"].detail["triggers"] == []
    # Trigger-summary fields are normalised to the shapes the panel assumes — strings for the
    # sub-line fields (`cron`/`glob`/`source`), lists for the label-like fields — and junk values
    # of the wrong container type are dropped instead of passed through raw.
    fmap = flowmap.build_flow_map(
        _spec(
            mixed={
                "triggers": [
                    {"type": "cron", "cron": 42, "glob": "src/**", "source": {"x": 1}},
                    {"type": "on_slack", "channels": "C1,C2", "source": "sentry"},
                ],
                "steps": [],
            }
        )
    )
    assert fmap.nodes["loop:mixed"].detail["triggers"] == [
        {"type": "cron", "glob": "src/**"},
        {"channels": ["C1", "C2"], "type": "on_slack", "source": "sentry"},
    ]


def test_flow_node_detail_cannot_shadow_node_fields():
    # `to_dict` spreads `detail` over the node fields, so a colliding detail key would silently
    # shadow the node's own value — construction rejects it instead.
    with pytest.raises(ValueError, match="label"):
        flowmap.FlowNode("n", NodeKind.LOOP, "L", "L", {"label": "shadow"})
    node = flowmap.FlowNode("n", NodeKind.LOOP, "L", "L", {"description": "d"})
    assert node.to_dict() == {"id": "n", "kind": "loop", "label": "L", "loop": "L", "description": "d"}


# ---------------------------------------------------------------- effects


def test_every_builtin_step_type_is_known_to_the_effect_table_or_has_none():
    # A new built-in producer must declare its effects here (ADR 0092, consequences).
    producers = {"issue", "pr", "pr_merge", "alert_route"}
    assert set(flowmap.BUILTIN_EFFECTS) == producers
    assert producers <= set(config.STEP_TYPES)


def test_issue_effects_of_other_actions_and_literal_numbers():
    assert flowmap.step_effects({"type": "issue", "action": "list"}) == []
    assert flowmap.step_effects({"type": "issue", "action": "close", "number": "12"}) == [
        Effect(EffectOp.CLOSE, ItemKind.ISSUE, "")
    ]
    assert flowmap.step_effects({"type": "pr_merge", "pr": "{other}"})[0].target == "other"
    assert flowmap.step_effects({"type": "issue", "action": "label", "labels": 5})[0].labels == ("5",)
    assert flowmap.step_effects({"type": "alert_route", "routes": "bad"}) == []
    assert flowmap.step_effects({"type": "shell"}) == []


def test_issue_edit_with_a_state_change_is_a_producer():
    # ADR 0092 decision 1: `edit` on the item changes its state; the map must see the close — and the reopen.
    assert flowmap.step_effects({"type": "issue", "action": "edit", "number": "{pr_number}", "state": "closed"}) == [
        Effect(EffectOp.CLOSE, ItemKind.PR, "pr_number")
    ]
    assert flowmap.step_effects({"type": "issue", "action": "edit", "number": "9", "state": "CLOSED"}) == [
        Effect(EffectOp.CLOSE, ItemKind.ISSUE, "")
    ]
    assert flowmap.step_effects({"type": "issue", "action": "edit", "state": "open"}) == [
        Effect(EffectOp.REOPEN, ItemKind.ISSUE, "issue_number")
    ]
    # The schema allows only open/closed; any other edit state is not a state change the map can see.
    assert flowmap.step_effects({"type": "issue", "action": "edit", "number": "{pr_number}", "state": "{st}"}) == []
    # An edit without a state change (title/body only) changes no work-item state the map can see.
    assert flowmap.step_effects({"type": "issue", "action": "edit", "title": "x"}) == []


def test_editing_the_runs_pr_closed_feeds_a_closed_state_consumer():
    fmap = flowmap.build_flow_map(
        _spec(
            approve=_pr_loop(
                ["dev"],
                steps=[{"type": "issue", "action": "edit", "number": "{pr_number}", "state": "closed"}],
            ),
            archive=_pr_loop(["dev"], states=["closed"]),
        )
    )
    assert _handoffs(fmap) == {("approve", "archive"): "certain"}


def test_a_label_after_a_close_feeds_closed_state_consumers_not_open_ones():
    # Round-5 review point 2: a LABEL step does not change the state — the hand-off leaves the item
    # in the state an earlier step put it in. A label after a close must not feed an open-issue
    # consumer as certain/open; the closed-state PR consumer gets the hand-off instead.
    fmap = flowmap.build_flow_map(
        _spec(
            closer=_pr_loop(
                ["dev"],
                steps=[
                    {"type": "issue", "action": "edit", "number": "{pr_number}", "state": "closed"},
                    {"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["done"]},
                ],
            ),
            archive=_pr_loop(["dev", "done"], states=["closed"]),
            review=_pr_loop(["dev", "done"]),
        )
    )
    handoffs = _handoffs(fmap)
    assert ("closer", "archive") in handoffs  # closed PRs: the label hand-off feeds them
    assert ("closer", "review") not in handoffs  # open PRs only: the item is closed, no edge


def test_a_label_after_a_merge_does_not_feed_open_state_consumers():
    # Round-5 review point 2, symmetric case: a pr_merge step followed by a label leaves the PR
    # merged — a closed-state consumer sees it (merged counts as closed), an open one does not.
    fmap = flowmap.build_flow_map(
        _spec(
            merger=_pr_loop(
                ["dev"],
                steps=[
                    {"type": "pr_merge", "pr": "{pr_number}"},
                    {"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["done"]},
                ],
            ),
            archive=_pr_loop(["dev", "done"], states=["closed"]),
            review=_pr_loop(["dev", "done"]),
        )
    )
    handoffs = _handoffs(fmap)
    assert ("merger", "archive") in handoffs
    assert ("merger", "review") not in handoffs


def test_a_label_after_a_mixed_state_trigger_is_never_certain():
    # A loop that may have started for an open or closed PR tracks the state as unknown: a later
    # label step inherits that unknown state, so no consumer can be certain of the hand-off.
    fmap = flowmap.build_flow_map(
        _spec(
            editor=_pr_loop(
                ["dev"],
                states=["open", "closed"],
                steps=[{"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["done"]}],
            ),
            archive=_pr_loop(["dev", "done"], states=["closed"]),
            review=_pr_loop(["dev", "done"]),
        )
    )
    handoffs = _handoffs(fmap)
    assert handoffs.get(("editor", "archive")) == "possible"
    assert handoffs.get(("editor", "review")) == "possible"


def test_a_closed_state_trigger_seeds_the_item_closed():
    # Round-6 review point 1: a loop started by `on_pr states=[closed]` tracks its PR as closed (possibly
    # merged, which also counts as closed) — a following label step must not make a certain/open
    # hand-off that cannot fire, and the closed-state consumer must get the edge.
    fmap = flowmap.build_flow_map(
        _spec(
            archive=_pr_loop(
                ["dev"],
                states=["closed"],
                steps=[{"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["ready"]}],
            ),
            review=_pr_loop(["dev", "ready"]),  # default: open only
            cleanup=_pr_loop(["dev", "ready"], states=["closed"]),
        )
    )
    handoffs = _handoffs(fmap)
    assert ("archive", "review") not in handoffs  # the item is closed: an open-only trigger never fires
    assert handoffs.get(("archive", "cleanup")) == "certain"


def test_mixed_state_triggers_seed_an_unknown_state():
    # Round-6 review point 1: triggers that disagree on the state (one open, one closed) leave the
    # started item's state unknown — a later label step is possible, never certain, towards both
    # open and closed consumers.
    fmap = flowmap.build_flow_map(
        _spec(
            mixed={
                "triggers": [
                    {"type": "on_pr", "labels": ["dev"]},
                    {"type": "on_pr", "labels": ["dev"], "states": ["closed"]},
                ],
                "steps": [{"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["ready"]}],
            },
            review=_pr_loop(["dev", "ready"]),
            cleanup=_pr_loop(["dev", "ready"], states=["closed"]),
        )
    )
    handoffs = _handoffs(fmap)
    assert handoffs.get(("mixed", "review")) == "possible"
    assert handoffs.get(("mixed", "cleanup")) == "possible"


def test_a_states_list_spanning_open_and_closed_seeds_an_unknown_state():
    # Round-6 review point 1, the single-trigger form of the mixed case.
    fmap = flowmap.build_flow_map(
        _spec(
            both=_pr_loop(
                ["dev"],
                states=["open", "closed"],
                steps=[{"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["ready"]}],
            ),
            review=_pr_loop(["dev", "ready"]),
            cleanup=_pr_loop(["dev", "ready"], states=["closed"]),
        )
    )
    handoffs = _handoffs(fmap)
    assert handoffs.get(("both", "review")) == "possible"
    assert handoffs.get(("both", "cleanup")) == "possible"


def test_the_handoff_serialisation_carries_the_state_semantics():
    # to_dict must carry state_changed/state_unknown so the renderer can tell a real reopen and an
    # unknown-state hand-off from a no-op label step. The reopen is on a closed-seeded item (a reopen
    # of an item already open is not a visible state change and carries state_changed=False).
    fmap = flowmap.build_flow_map(
        _spec(
            mixed=_pr_loop(
                ["dev"],
                states=["open", "closed"],
                steps=[{"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["done"]}],
            ),
            reopen=_pr_loop(
                ["dev"],
                states=["closed"],
                steps=[{"type": "issue", "action": "edit", "number": "{pr_number}", "state": "open"}],
            ),
            archive=_pr_loop(["dev"], states=["closed"]),
        )
    )
    data = fmap.to_dict()
    nodes = {n["id"]: n for n in data["nodes"]}
    assert "loop:mixed" in nodes and "loop:reopen" in nodes
    mixed = [h for s in nodes["loop:mixed"]["steps"] for h in s["handoffs"]]
    assert mixed and all(h["state_unknown"] and not h["state_changed"] for h in mixed)
    reopened = [h for s in nodes["loop:reopen"]["steps"] for h in s["handoffs"]]
    assert reopened and all(h["state_changed"] and not h["state_unknown"] and h["state"] == "open" for h in reopened)


def test_a_label_step_on_an_already_closed_item_starts_nothing():
    # Round-7 review point 1: the state an earlier step (or the trigger) put the item in is carried, but
    # it is not a change of this step. A label step adding a label no consumer filters on must not make
    # a certain hand-off — the close step's edge stays, the label step's disappears.
    fmap = flowmap.build_flow_map(
        _spec(
            closer=_pr_loop(
                ["dev"],
                steps=[
                    {"type": "issue", "action": "close", "number": "{pr_number}"},
                    {"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["unrelated"]},
                ],
            ),
            after=_pr_loop(["dev"], states=["closed"]),
        )
    )
    steps = [e.step for e in fmap.edges if e.kind is EdgeKind.HANDOFF]
    assert steps == [0]  # the close step (a state change of its own); the label step starts nothing
    close = next(e for e in fmap.edges if e.kind is EdgeKind.HANDOFF)
    assert close.handoff is not None and close.handoff.state_changed  # the step changed the state itself


def test_a_closed_started_loop_with_an_unrelated_label_starts_nothing():
    # Round-7 review point 1, the trigger-seeded form: a loop started by `on_pr states=[closed]` tracks
    # its PR as closed; a label step adding a label the consumer does not require must not make a
    # certain self-edge or a certain edge to the consumer (the old `state is not OPEN` term did).
    fmap = flowmap.build_flow_map(
        _spec(
            archive=_pr_loop(
                ["dev"],
                states=["closed"],
                steps=[{"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["unrelated"]}],
            ),
            watcher=_pr_loop(["dev"], states=["closed"]),
        )
    )
    assert [e for e in fmap.edges if e.kind is EdgeKind.HANDOFF] == []


def test_a_pr_step_may_feed_a_consumer_whose_other_labels_are_unknown():
    # Round-7 review point 2: the `pr` step reuses an open PR and only adds labels, so the PR may carry
    # labels the spec does not name. A consumer requiring an extra unknown label gets a possible edge
    # (decision 2: the step adds a required label, the others are unknown) instead of no edge at all.
    fmap = flowmap.build_flow_map(
        _spec(
            develop=_manual({"type": "pr", "labels": ["dev"]}),
            review=_pr_loop(["dev", "extra"]),
            unrelated=_pr_loop(["fabrikant"]),  # the step adds none of these: still no edge
        )
    )
    handoffs = _handoffs(fmap)
    assert handoffs.get(("develop", "review")) == "possible"
    assert ("develop", "unrelated") not in handoffs


def test_a_state_change_does_not_make_a_missing_label_reachable():
    # A state change says nothing about labels. A complete item (created with exactly its labels)
    # missing a required label never carries it, so the consumer for it gets no edge.
    one = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {"type": "issue", "action": "create", "emit": "issue_number", "labels": ["a"]},
                {"type": "issue", "action": "edit", "number": "{issue_number}", "state": "closed"},
                {"type": "issue", "action": "edit", "number": "{issue_number}", "state": "open"},
            ),
            greedy=_issue_loop(["a", "b"]),
        )
    )
    assert ("maker", "greedy") not in _handoffs(one)  # `b` is surely absent; the state change adds nothing
    # The same edit on an item the loop did NOT create stays possible (decision 2): the started item may
    # carry `b` from elsewhere, and the step changes the state concretely.
    split = flowmap.build_flow_map(
        _spec(
            editor=_pr_loop(
                ["a"],
                steps=[{"type": "issue", "action": "edit", "number": "{pr_number}", "state": "closed"}],
            ),
            greedy=_pr_loop(["a", "b"], states=["closed"]),
        )
    )
    handoffs = _handoffs(split)
    assert handoffs.get(("editor", "greedy")) == "possible"  # incomplete item, concrete state change


def test_a_remove_wildcard_does_not_make_a_missing_label_reachable():
    # Round-8 review point 1, the remove-only wildcard form: a `"{label}"` in remove_labels may take any
    # label away, but it can never make one present. A complete item missing a required label starts
    # nothing for the consumer that requires it.
    one = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {"type": "issue", "action": "create", "emit": "issue_number", "labels": ["a"]},
                {"type": "issue", "action": "label", "number": "{issue_number}", "remove_labels": ["{label}"]},
            ),
            greedy=_issue_loop(["a", "b"]),
        )
    )
    assert ("maker", "greedy") not in _handoffs(one)


def test_an_added_wildcard_may_reach_a_missing_label():
    # Round-8 review point 1, the reachable form: a `"{label}"` in the ADD list may be any label at
    # runtime, including one the consumer requires — the hand-off stays possible.
    fmap = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {"type": "issue", "action": "create", "emit": "issue_number", "labels": ["a"]},
                {"type": "issue", "action": "label", "number": "{issue_number}", "labels": ["{label}"]},
            ),
            greedy=_issue_loop(["a", "b"]),
        )
    )
    assert _handoffs(fmap).get(("maker", "greedy")) == "possible"


def test_one_wildcard_never_covers_two_missing_labels():
    # Each runtime-variable entry substitutes to exactly one label, so one `{label}` entry can place at
    # most one label: a complete item (created with exactly its labels) missing TWO required labels is
    # not reachable through a single wildcard — no edge, however the wildcard branches down.
    fmap = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {"type": "issue", "action": "create", "emit": "issue_number", "labels": ["a"]},
                {"type": "issue", "action": "label", "number": "{issue_number}", "labels": ["{label}"]},
            ),
            greedy=_issue_loop(["a", "b", "c"]),
        )
    )
    assert ("maker", "greedy") not in _handoffs(fmap)


def test_a_wildcard_covers_the_missing_labels_it_can_number():
    # The count is a budget: the wildcards plus `maybe` (inherit_labels) must explain every missing label
    # the step does not otherwise add. One wildcard + one inherited label explains two missing labels.
    fmap = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {
                    "type": "issue",
                    "action": "create",
                    "emit": "issue_number",
                    "labels": ["a", "{label}"],
                    "inherit_labels": ["b"],
                },
            ),
            greedy=_issue_loop(["a", "b", "c"]),
        )
    )
    # missing = {c}; the added wildcard may BE `c` (the inherited `b` is not missing).
    assert _handoffs(fmap).get(("maker", "greedy")) == "possible"
    # Two missing labels, one wildcard and no inheritance: not explainable, no edge.
    two = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {"type": "issue", "action": "create", "emit": "issue_number", "labels": ["a"], "inherit_labels": ["b"]},
                {"type": "issue", "action": "label", "number": "{issue_number}", "labels": ["{label}"]},
            ),
            greedy=_issue_loop(["a", "b", "c", "d"]),
        )
    )
    # missing = {c, d}; the single wildcard explains at most one of them, `maybe` ({b}) is not missing.
    assert ("maker", "greedy") not in _handoffs(two)


def test_a_wildcard_on_a_started_item_may_reach_a_missing_label():
    # Round-11 review point 2, the started-item form: the loop never created the item (it was started
    # for a trigger with no labels), so it may carry labels no spec names. A wildcard-only step counts
    # as the step's concrete change — the `{label}` may BE one required label and the started item may
    # carry the rest (ADR 0092 decision 2's possible case): a possible edge, not none.
    fmap = flowmap.build_flow_map(
        _spec(
            maker=_issue_loop(
                None, steps=[{"type": "issue", "action": "label", "number": "{issue_number}", "labels": ["{label}"]}]
            ),
            greedy=_issue_loop(["a", "b"]),
        )
    )
    assert _handoffs(fmap).get(("maker", "greedy")) == "possible"


def test_a_wildcard_on_a_pr_step_may_reach_a_missing_label():
    # Round-11 review point 2, the pr-step form: a `pr` step reuses an open PR (incomplete=True) and
    # adds its labels, so the PR may carry labels the spec does not name. A wildcard label counts as
    # the step's concrete change — the `{label}` may BE the label the consumer requires and the reused
    # PR may carry the rest: a possible edge. The budget does NOT bound this (the item is not declared),
    # so a consumer whose only label the wildcard could be still gets a possible edge.
    fmap = flowmap.build_flow_map(
        _spec(
            develop=_manual({"type": "pr", "labels": ["dev", "{label}"]}),
            review=_pr_loop(["dev", "extra"]),
        )
    )
    assert _handoffs(fmap).get(("develop", "review")) == "possible"


def test_a_created_wildcard_label_is_remembered_by_a_later_label_step():
    # A wildcard label placed by an earlier step can still explain a missing required label in a later
    # hand-off: the created item may carry `c` from the `{label}`, and the label step adds `b`.
    for step_labels, required in ((["b"], ["b", "c"]), (["x"], ["x", "c"])):
        fmap = flowmap.build_flow_map(
            _spec(
                maker=_manual(
                    {"type": "issue", "action": "create", "emit": "issue_number", "labels": ["{label}"]},
                    {"type": "issue", "action": "label", "number": "{issue_number}", "labels": step_labels},
                ),
                greedy=_issue_loop(required),
            )
        )
        edges = [e for e in fmap.edges if e.kind is EdgeKind.HANDOFF and e.target == "loop:greedy"]
        assert [(e.step, e.certainty) for e in edges] == [(1, Certainty.POSSIBLE)]


def test_a_wildcard_from_an_earlier_label_step_is_remembered():
    # The wildcard from step 1 is not forgotten by step 2: the item may carry `c` and the later label adds `b`.
    fmap = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {"type": "issue", "action": "create", "emit": "issue_number", "labels": ["a"]},
                {"type": "issue", "action": "label", "number": "{issue_number}", "labels": ["{label}"]},
                {"type": "issue", "action": "label", "number": "{issue_number}", "labels": ["b"]},
            ),
            greedy=_issue_loop(["a", "b", "c"]),
        )
    )
    edges = [e for e in fmap.edges if e.kind is EdgeKind.HANDOFF and e.target == "loop:greedy"]
    assert [(e.step, e.certainty) for e in edges] == [(2, Certainty.POSSIBLE)]


def test_a_carried_wildcard_does_not_re_place_a_removed_label():
    # A wildcard label from an earlier step is gone once a later step removes it: the carried budget must
    # not explain the removed label again (only a wildcard added by the removing step could re-place it).
    fmap = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {"type": "issue", "action": "create", "emit": "issue_number", "labels": ["a", "{label}"]},
                {
                    "type": "issue",
                    "action": "label",
                    "number": "{issue_number}",
                    "labels": ["b"],
                    "remove_labels": ["c"],
                },
            ),
            greedy=_issue_loop(["a", "b", "c"]),
        )
    )
    # The label step adds `b` but surely removed `c`; the earlier wildcard cannot put `c` back.
    assert _handoffs(fmap) == {}


def test_an_unrelated_step_does_not_re_emit_a_carried_wildcard():
    # Round-14 review point 1a: a carried wildcard is a possibility of the ITEM, not a change of the
    # STEP. As with `inherit_labels`, an unrelated later step must not re-emit a possible edge; the
    # create step's own wildcard is still a change, so step 0 emits and step 1 does not.
    fmap = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {"type": "issue", "action": "create", "emit": "issue_number", "labels": ["a", "{label}"]},
                {"type": "issue", "action": "label", "number": "{issue_number}", "labels": ["unrelated"]},
            ),
            greedy=_issue_loop(["a", "c"]),
        )
    )
    edges = [e for e in fmap.edges if e.kind is EdgeKind.HANDOFF and e.target == "loop:greedy"]
    assert [(e.step, e.certainty) for e in edges] == [(0, Certainty.POSSIBLE)]


def test_a_same_step_remove_wins_over_its_added_wildcard():
    # Round-14 review point 1b: `_label` adds first and removes afterwards, so a label this step
    # literally removes cannot be re-placed by the same step's `{label}` wildcard.
    fmap = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {"type": "issue", "action": "create", "emit": "issue_number", "labels": ["a"]},
                {
                    "type": "issue",
                    "action": "label",
                    "number": "{issue_number}",
                    "labels": ["{label}"],
                    "remove_labels": ["c"],
                },
            ),
            greedy=_issue_loop(["a", "c"]),
        )
    )
    assert _handoffs(fmap) == {}


def test_a_wildcard_followed_by_a_close_feeds_a_closed_consumer_possibly():
    fmap = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {"type": "pr", "labels": ["{label}"]},
                {"type": "issue", "action": "close", "number": "{pr_number}"},
            ),
            archive=_pr_loop(["c"], states=["closed"]),
        )
    )
    edges = [e for e in fmap.edges if e.kind is EdgeKind.HANDOFF and e.target == "loop:archive"]
    assert any(e.step == 1 and e.certainty is Certainty.POSSIBLE for e in edges)


def test_close_then_close_emits_exactly_one_edge():
    # A step must change the state itself to be concrete: the first close changes open -> closed, the
    # second close sets the state the item is already in — it emits nothing.
    fmap = flowmap.build_flow_map(
        _spec(
            closer=_pr_loop(
                ["dev"],
                steps=[
                    {"type": "issue", "action": "close", "number": "{pr_number}"},
                    {"type": "issue", "action": "close", "number": "{pr_number}"},
                ],
            ),
            archive=_pr_loop(["dev"], states=["closed"]),
        )
    )
    steps = [e.step for e in fmap.edges if e.kind is EdgeKind.HANDOFF]
    assert steps == [0]  # the first close only


def test_only_the_merging_step_exits_to_the_merged_node():
    # Round-8 review point 2: since round 5 a label hand-off carries the merged state of an earlier merge.
    # The exit edge belongs to the step that MERGES (effect.op), not to every later step carrying the
    # state — merge-then-label-twice draws exactly one merge edge, at the merge step.
    fmap = flowmap.build_flow_map(
        _spec(
            merger=_pr_loop(
                ["dev"],
                steps=[
                    {"type": "pr_merge", "pr": "{pr_number}"},
                    {"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["done"]},
                    {"type": "issue", "action": "label", "number": "{pr_number}", "labels": ["again"]},
                ],
            ),
            archive=_pr_loop(["dev", "done"], states=["closed"]),
        )
    )
    merge_edges = [e for e in fmap.edges if e.kind is EdgeKind.MERGE]
    assert len(merge_edges) == 1
    assert merge_edges[0].step == 0
    # The carried state still feeds the closed-state consumer through the merge hand-off.
    assert ("merger", "archive") in _handoffs(fmap)


def test_malformed_plugin_effect_shapes_are_contained(monkeypatch):
    # A plugin Effect with a malformed field must not turn
    # the viewer into a 500 or a wrong map — the shapes are validated strictly where the effect is
    # materialised (a plain-str op matches the StrEnum by equality but dispatches with `is`, a str labels
    # field iterates per character, a non-str element raises in the placeholder search, a non-ItemKind
    # item raises at serialisation). A malformed one is logged and dropped like a bad return.
    def handler(ctx, step, emit):
        return {"ok": True, "summary": ""}

    registry.register_step(
        "bad_shape",
        handler,
        flow_effects=cast(
            flowmap.EffectsFn,
            lambda step: [
                # The casts model a plugin that ignores the declared contract — exactly what a broken
                # third-party plugin does (as in test_a_broken_plugin_return_value_is_contained).
                Effect(cast(EffectOp, "not-an-op"), ItemKind.ISSUE, "issue_number"),  # unknown op
                Effect(EffectOp.LABEL, ItemKind.ISSUE, "issue_number", labels=cast(tuple, "ready")),  # str: per-char
                Effect(EffectOp.LABEL, ItemKind.ISSUE, "issue_number", labels=cast(tuple, (123,))),  # non-str element
                Effect(EffectOp.CREATE, cast(ItemKind, "banana"), "issue_number", ("synced",)),  # non-ItemKind
                Effect(EffectOp.ROUTE, routes=cast(tuple, (("cat",),))),  # non-pair route
                Effect(EffectOp.LABEL, ItemKind.ISSUE, "issue_number", labels=cast(tuple, 42)),  # non-iterable
                # A non-list routes container raised inside the validator before the per-field check: the
                # outer try then dropped the plugin's WHOLE return, valid siblings included.
                Effect(EffectOp.ROUTE, routes=cast(tuple, 42)),
                Effect(EffectOp.CREATE, ItemKind.ISSUE, "issue_number", ("synced",)),  # the one good effect
            ],
        ),
    )
    try:
        fmap = flowmap.build_flow_map(_spec(broken=_manual({"type": "bad_shape"}), work=_issue_loop(["synced"])))
        fmap.to_dict()  # serialisation must not raise either (the non-ItemKind item would)
        assert _handoffs(fmap) == {("broken", "work"): "certain"}  # only the valid effect contributes
    finally:
        registry.unregister_step("bad_shape")


def test_a_plain_str_op_is_not_a_dispatch_member(monkeypatch):
    # Round-9 review point 1: `op="label"` (a plain str) passes a StrEnum membership check by equality,
    # but _apply dispatches with `is` — without the strict isinstance check it would fall through to the
    # close branch and serialise a label step as closed/state-changed.
    def handler(ctx, step, emit):
        return {"ok": True, "summary": ""}

    registry.register_step(
        "str_op",
        handler,
        flow_effects=cast(
            flowmap.EffectsFn,
            lambda step: [Effect(cast(EffectOp, "label"), ItemKind.ISSUE, "issue_number", ("ready",))],
        ),
    )
    try:
        fmap = flowmap.build_flow_map(_spec(s=_manual({"type": "str_op"}), work=_issue_loop(["ready"])))
        assert _handoffs(fmap) == {}  # the malformed effect contributes no edge
        # ... and no hand-off at all: with a shallow check the plain-str op fell through to the close
        # branch and the drill-down showed the "label" step as a closed/state-changed hand-off.
        steps = fmap.nodes[flowmap.loop_node_id("s")].detail["steps"]
        assert all(not s["handoffs"] for s in steps)
    finally:
        registry.unregister_step("str_op")


def test_an_unrelated_step_does_not_re_emit_an_inherited_label():
    # Round-9 review point 2: `maybe` (inherit_labels) is a possibility of the ITEM, not a change of the
    # STEP. The create step's hand-off feeds the consumer; an unrelated later step (adds no required
    # label, removes no excluded label, changes no state) must not emit a second edge through `maybe`.
    fmap = flowmap.build_flow_map(
        _spec(
            maker=_manual(
                {
                    "type": "issue",
                    "action": "create",
                    "emit": "issue_number",
                    "labels": ["a"],
                    "inherit_labels": ["b"],
                },
                {"type": "issue", "action": "label", "number": "{issue_number}", "labels": ["unrelated"]},
            ),
            greedy=_issue_loop(["a", "b"]),
        )
    )
    edges = [e for e in fmap.edges if e.kind is EdgeKind.HANDOFF and e.target == "loop:greedy"]
    assert [e.step for e in edges] == [0]  # the create step only; the unrelated step (step 1) emits nothing
    assert edges[0].certainty is Certainty.POSSIBLE  # the item may carry `b` via inherit_labels


def test_attach_memories_lowercases_the_reference_repo():
    # Round-8 review nit 2: the tag path used the raw repo while the scope path lowered it — one form,
    # whatever the caller passed.
    out = flowmap.attach_memories([_memory("9", tags=["issue:7"])], ["l"], "Owner/Repo").to_dict()
    assert [(m["memory_id"], m["issue"], m["link"]) for m in out["issues"]] == [("mem_9", "owner/repo#7", "tag")]


def test_plugin_steps_declare_their_effects(monkeypatch):
    def handler(ctx, step, emit):
        return {"ok": True, "summary": ""}

    registry.register_step(
        "jira_sync",
        handler,
        flow_effects=lambda step: [Effect(EffectOp.CREATE, ItemKind.ISSUE, "issue_number", ("synced",))],
    )
    registry.register_step("plain_plugin", handler)
    try:
        fmap = flowmap.build_flow_map(
            _spec(sync=_manual({"type": "jira_sync"}, {"type": "plain_plugin"}), work=_issue_loop(["synced"]))
        )
        assert _handoffs(fmap) == {("sync", "work"): "certain"}
    finally:
        registry.unregister_step("jira_sync")
        registry.unregister_step("plain_plugin")


def test_a_multi_effect_plugin_step_gets_unique_edge_ids():
    # A plugin step returning several effects can hand off to the same consumer trigger more than
    # once (CREATE then LABEL of the same label), and a route effect can repeat a (category, target)
    # pair — edge ids are keyed by producer step + consumer trigger, so repeats must not mint the
    # same id twice. The first edge keeps the plain id; only repeats are suffixed.
    def handler(ctx, step, emit):
        return {"ok": True, "summary": ""}

    registry.register_step(
        "multi",
        handler,
        flow_effects=lambda step: [
            Effect(EffectOp.CREATE, ItemKind.ISSUE, "issue_number", ("a",)),
            Effect(EffectOp.LABEL, ItemKind.ISSUE, "issue_number", ("a",)),
            Effect(EffectOp.ROUTE, routes=(("bug", "work"), ("bug", "work"))),
        ],
    )
    try:
        fmap = flowmap.build_flow_map(_spec(src=_manual({"type": "multi"}), work=_issue_loop(["a"])))
    finally:
        registry.unregister_step("multi")
    handoff_ids = [e.id for e in fmap.edges if e.kind is EdgeKind.HANDOFF]
    route_ids = [e.id for e in fmap.edges if e.kind is EdgeKind.ROUTE]
    assert handoff_ids == ["src#0->work@0", "src#0->work@0#2"]
    assert route_ids == ["src#0~bug->work", "src#0~bug->work#2"]
    assert len({e.id for e in fmap.edges}) == len(fmap.edges)


def test_a_broken_plugin_return_value_is_contained(monkeypatch):
    # Round-5 review nit 2: a plugin returning None or non-Effect items must not turn the viewer into a 500 —
    # the bad return is logged and dropped, like a raising one. The casts model a plugin that ignores the
    # declared EffectsFn contract — exactly what a broken third-party plugin does.
    def handler(ctx, step, emit):
        return {"ok": True, "summary": ""}

    registry.register_step("bad_none", handler, flow_effects=cast(flowmap.EffectsFn, lambda step: None))
    registry.register_step(
        "bad_items", handler, flow_effects=cast(flowmap.EffectsFn, lambda step: [None, "not-an-effect", 42])
    )
    try:
        fmap = flowmap.build_flow_map(
            _spec(
                broken=_manual({"type": "bad_none"}, {"type": "bad_items"}, {"type": "shell", "cmd": "true"}),
                work=_issue_loop(["synced"]),
            )
        )
        assert _handoffs(fmap) == {}
        # All three steps survive in the drill-down; the broken ones simply contribute no edges.
        steps = fmap.nodes[flowmap.loop_node_id("broken")].detail["steps"]
        assert [s["index"] for s in steps] == [0, 1, 2]
        assert all(not s["handoffs"] for s in steps)
    finally:
        registry.unregister_step("bad_none")
        registry.unregister_step("bad_items")


def test_entry_point_plugins_keep_their_flow_effects(monkeypatch):
    """A ``StepPlugin`` loaded via an entry point keeps its ``flow_effects``.

    ``load_entry_points`` re-registers the plugin's handler itself; it must forward the effect function too,
    or a packaged plugin (the documented route for schema/worktree plugins, sdk.py) silently contributes
    no flow edges."""
    plugin = registry.StepPlugin(
        "ep_sync",
        lambda ctx, step, emit: {"ok": True, "summary": ""},
        flow_effects=lambda step: [Effect(EffectOp.CREATE, ItemKind.ISSUE, "issue_number", ("synced",))],
    )

    class _EP:
        name = "ep_sync"

        def load(self):
            return plugin

    import importlib.metadata as md

    monkeypatch.setattr(md, "entry_points", lambda group=None: [_EP()])
    monkeypatch.setattr(registry, "_entry_points_loaded", False)  # the loader runs once per process
    try:
        registry.load_entry_points(force=True)
        assert registry.get_step("ep_sync") is not None
        fmap = flowmap.build_flow_map(_spec(sync=_manual({"type": "ep_sync"}), work=_issue_loop(["synced"])))
        assert _handoffs(fmap) == {("sync", "work"): "certain"}
    finally:
        registry.unregister_step("ep_sync")


def test_a_raising_plugin_effect_does_not_break_the_map(monkeypatch):
    """A plugin whose ``flow_effects`` raises is logged and skipped, never a 500."""
    registry.register_step(
        "broken_sync",
        lambda ctx, step, emit: {"ok": True, "summary": ""},
        flow_effects=lambda step: (_ for _ in ()).throw(RuntimeError("plugin bug")),
    )
    try:
        fmap = flowmap.build_flow_map(_spec(sync=_manual({"type": "broken_sync"}), work=_issue_loop(["synced"])))
        assert _handoffs(fmap) == {}
    finally:
        registry.unregister_step("broken_sync")


def test_remove_then_label_keeps_the_handoff_certain():
    """The real label handler adds first and removes afterwards: a label in both lists ends removed
    — `gone` must mirror that remove-wins, or the certainty fix over-downgrades."""
    fmap = flowmap.build_flow_map(
        _spec(
            tidy=_issue_loop(
                [],
                steps=[
                    {"type": "issue", "action": "label", "labels": ["hold"], "remove_labels": ["hold"]},
                    {"type": "issue", "action": "label", "labels": ["ready"]},
                ],
            ),
            develop=_issue_loop(["ready"], exclude=["hold"]),
        )
    )
    assert _handoffs(fmap) == {("tidy", "develop"): "certain"}
    assert "external:develop:0" not in fmap.nodes


def test_remove_then_close_keeps_the_handoff_certain():
    """``removed_ever`` rides on every hand-off, not just the LABEL ones:
    removing `hold` and then closing the PR feeds a closed-state consumer that excludes `hold`. The
    consumer's `dev` label comes from the loop's own trigger (the PR it runs on), as in real loops."""
    fmap = flowmap.build_flow_map(
        _spec(
            tidy=_pr_loop(
                ["dev"],
                steps=[
                    {"type": "issue", "action": "label", "number": "{pr_number}", "remove_labels": ["hold"]},
                    {"type": "issue", "action": "close", "number": "{pr_number}"},
                ],
            ),
            after_close=_pr_loop(["dev"], states=["closed"], exclude=["hold"]),
        )
    )
    edges = _handoffs(fmap)
    assert edges[("tidy", "after_close")] == "certain"
    assert "external:after_close:0" not in fmap.nodes


def test_remove_then_reopen_feeds_the_open_state_consumer():
    """REOPEN carries the removed labels too, and its state change is concrete for open-state consumers."""
    fmap = flowmap.build_flow_map(
        _spec(
            tidy=_pr_loop(
                ["dev"],
                steps=[
                    {"type": "issue", "action": "label", "number": "{pr_number}", "remove_labels": ["hold"]},
                    {"type": "issue", "action": "edit", "number": "{pr_number}", "state": "open"},
                ],
            ),
            after_open=_pr_loop(["dev"], exclude=["hold"]),
        )
    )
    assert _handoffs(fmap)[("tidy", "after_open")] == "certain"


# ---------------------------------------------------------------- memories


def _memory(mid: str, scopes=(), tags=(), title="t") -> MemoryVersion:
    content = MemoryContent("gotcha", title, "body", tuple(ScopeBinding(*s) for s in scopes), tuple(tags))
    return MemoryVersion(
        id="mv_" + mid,
        memory_id="mem_" + mid,
        version=1,
        project="p",
        content=content,
        status=MemoryStatus.ACTIVE,
        content_hash="h",
        created_by="a",
        approved_by="b",
        created_at="2026-12-15",
    )


def test_memories_attach_to_loops_and_issues():
    mems = [
        _memory("1", scopes=[("loop", "develop")]),
        _memory("2", scopes=[("loop", "gone"), ("epic", "#12")], tags=["issue:12", "issue:13", "other"]),
        _memory("3", scopes=[("epic", "X/Y#4"), ("epic", "not an issue"), ("project", "")]),
    ]
    att = flowmap.attach_memories(mems, ["develop"], REPO).to_dict()
    assert att["loops"] == {"develop": [{"memory_id": "mem_1", "kind": "gotcha", "title": "t", "link": "scope"}]}
    assert [(m["memory_id"], m["issue"], m["link"]) for m in att["issues"]] == [
        ("mem_2", "o/r#12", "scope"),  # bound and tagged: the binding wins
        ("mem_2", "o/r#13", "tag"),
        ("mem_3", "x/y#4", "scope"),
    ]
    assert all("body" not in m for m in att["issues"])
    assert MemoryLink.TAG.value == "tag"


# ---------------------------------------------------------------- endpoint


@pytest.fixture
def flow_project(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "p.fabrikant.yaml").write_text(
        f"name: p\nroot: {tmp_path}\ngithub: {REPO}\nloops:\n"
        "  mk:\n    triggers: [{type: manual}]\n"
        "    steps: [{type: issue, action: create, title: t, labels: [a]}]\n"
        "  work:\n    triggers: [{type: on_issue, labels: [a]}]\n    steps: [{type: shell, cmd: 'true'}]\n"
    )
    monkeypatch.setattr(config, "PROJECTS_DIR", projects)
    return projects


def test_flow_endpoint(flow_project, monkeypatch):
    from fabrikant.server import endpoints_projects as ep

    class _Store:
        def active(self, project):
            assert project == "p"
            return [_memory("9", scopes=[("loop", "work")])]

    monkeypatch.setattr(ep, "memory_store", lambda: _Store())
    sent: list = []

    class _H(ep.ProjectEndpointsMixin):
        def _json(self, obj, status=200):
            sent.append((status, obj))

    _H._get_flow(_H.__new__(_H), "p")
    status, body = sent[0]
    assert status == 200
    assert [e["id"] for e in body["edges"] if e["kind"] == "handoff"] == ["mk#0->work@0"]
    assert body["memories"]["loops"]["work"][0]["memory_id"] == "mem_9"

    _H._get_flow(_H.__new__(_H), "missing")
    assert sent[1][0] == 404


def test_a_gate_with_fix_round_shows_its_round_budget():
    """ADR 0097: the drill-down shows a gate's opt-in fix rounds; other steps carry 0."""
    gate = {"type": "shell", "name": "test", "cmd": "pytest", "fix_round": {"max": 2, "agent": "changes"}}
    fmap = flowmap.build_flow_map(_spec(dev=_issue_loop(["a"], steps=[{"type": "shell", "cmd": "x"}, gate])))
    node = next(n for n in fmap.to_dict()["nodes"] if n["id"] == "loop:dev")
    assert [s["fix_rounds"] for s in node["steps"]] == [0, 2]


def test_pr_review_shows_its_configured_round_bound():
    """The drill-down shows pr_review's configured `max_rounds` (default 2; 0 = review-only)."""
    steps = [
        {"type": "pr_review", "name": "review1", "repo": "o/r", "model": "m", "max_rounds": 3},
        {"type": "pr_review", "name": "review2", "repo": "o/r", "model": "m"},
        {"type": "pr_review", "name": "review3", "repo": "o/r", "model": "m", "max_rounds": 0},
    ]
    fmap = flowmap.build_flow_map(_spec(dev=_issue_loop(["a"], steps=steps)))
    node = next(n for n in fmap.to_dict()["nodes"] if n["id"] == "loop:dev")
    assert [s["fix_rounds"] for s in node["steps"]] == [3, 2, 0]
