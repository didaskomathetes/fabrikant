"""Flow map: how issues and PRs travel between a project's loops (ADR 0092, ``docs/flow-map.md``).

Pure analysis of the *expanded* spec, no I/O: steps that create, label, edit, close or merge issues/PRs
(``issue``, ``pr``, ``pr_merge``, ``alert_route``; plugins via ``register_step(..., flow_effects=...)``)
are matched against the ``on_issue``/``on_pr`` triggers of the project's loops.

Labels are tracked per loop along its steps. A hand-off is **certain** when every required label is
known to be on the item and no excluded label can be; it is **possible** when a required or excluded
label is only maybe there (``{label}`` variables, ``inherit_labels``, items with unknown labels) or the
step is conditional. Triggers no loop feeds for certain get an entry node ("from people or outside this
project"); closes, merges and human gates end in exit nodes.

Only declared effects are visible: labels set by shell/agent steps or helper scripts are not.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from .steps.pr import normalize_labels
from .steps.registry import get_step


class Certainty(StrEnum):
    """How sure the map is that an effect fires a trigger."""

    CERTAIN = "certain"
    POSSIBLE = "possible"


class Kind(StrEnum):
    """What travels along an edge."""

    ISSUE = "issue"
    PR = "pr"
    ROUTE = "route"  # alert_route starts a loop directly


class Action(StrEnum):
    """What a step does to an item."""

    CREATE = "create"
    LABEL = "label"
    EDIT = "edit"
    REOPEN = "reopen"
    CLOSE = "close"
    MERGE = "merge"
    GATE = "gate"
    ROUTE = "route"


#: Actions after which the item is closed (exit nodes; only ``states: [closed]`` triggers still see it).
CLOSING_ACTIONS = frozenset({Action.CLOSE, Action.MERGE})
#: Actions that end a path in an exit node.
EXIT_ACTIONS = CLOSING_ACTIONS | {Action.GATE}
#: Trigger types that consume issues/PRs.
TRIGGER_KINDS = {"on_issue": Kind.ISSUE, "on_pr": Kind.PR}
#: Step keys that make a step conditional (its effect is then only possible).
CONDITION_KEYS = ("only_if", "skip_if_empty")
#: Node id of the shared "from people or outside this project" source (one per fed loop).
ENTRY_PREFIX = "entry:"
EXIT_PREFIX = "exit:"
_PR_NUMBER_VAR = "pr_number"
_STATE_CLOSED = "closed"
_STATE_OPEN = "open"


def _is_variable(label: str) -> bool:
    return "{" in label


@dataclass(frozen=True)
class Labels:
    """What the map knows about an item's labels.

    ``known``: certainly on the item; ``maybe``: possibly on it (e.g. ``inherit_labels``);
    ``open_ended``: further, unknown labels may be on it (``{var}`` labels, items from a trigger).
    """

    known: frozenset[str] = frozenset()
    maybe: frozenset[str] = frozenset()
    open_ended: bool = False

    @classmethod
    def of(cls, labels: Iterable[str], *, maybe: Iterable[str] = (), open_ended: bool = False) -> Labels:
        """Literal labels become ``known``; ``{var}`` labels make the set open-ended."""
        names = normalize_labels(labels)
        variable = any(_is_variable(n) for n in names)
        return cls(
            frozenset(n for n in names if not _is_variable(n)),
            frozenset(n for n in normalize_labels(maybe) if not _is_variable(n)),
            open_ended or variable or any(_is_variable(n) for n in normalize_labels(maybe)),
        )

    def has(self, label: str) -> Certainty | None:
        """Whether ``label`` is on the item: certain, possible or not at all (``None``)."""
        if label in self.known:
            return Certainty.CERTAIN
        if label in self.maybe or self.open_ended:
            return Certainty.POSSIBLE
        return None

    def add(self, other: Labels) -> Labels:
        """Labels after adding ``other`` (a known label stops being only maybe)."""
        known = self.known | other.known
        return Labels(known, (self.maybe | other.maybe) - known, self.open_ended or other.open_ended)

    def remove(self, labels: Iterable[str]) -> Labels:
        """Labels after removing ``labels`` (a ``{var}`` removal could hit any label: known ones turn maybe)."""
        names = normalize_labels(labels)
        if any(_is_variable(n) for n in names):
            return Labels(frozenset(), self.known | self.maybe, self.open_ended)
        gone = set(names)
        return Labels(self.known - gone, self.maybe - gone, self.open_ended)

    def to_dict(self) -> dict[str, Any]:
        """JSON form (sorted for stable output)."""
        return {"known": sorted(self.known), "maybe": sorted(self.maybe), "open_ended": self.open_ended}


@dataclass(frozen=True)
class FlowEffect:
    """One effect of a step on an issue/PR (or, for ``route``, on another loop).

    Plugins return these from their ``flow_effects`` callable. ``labels`` is the item's label state
    *after* the step; ``target`` names the loop of a ``route``.
    """

    kind: Kind
    action: Action
    labels: Labels = field(default_factory=Labels)
    target: str = ""
    conditional: bool = False

    @property
    def closed(self) -> bool:
        """Whether the item is closed after the effect."""
        return self.action in CLOSING_ACTIONS


@dataclass(frozen=True)
class Trigger:
    """An ``on_issue``/``on_pr`` trigger as far as the map needs it."""

    kind: Kind
    labels: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    states: tuple[str, ...] = (_STATE_OPEN,)

    @classmethod
    def from_spec(cls, trig: Mapping[str, Any]) -> Trigger | None:
        """The trigger for an ``on_issue``/``on_pr`` mapping, else ``None``."""
        kind = TRIGGER_KINDS.get(str(trig.get("type") or ""))
        if kind is None:
            return None
        states = tuple(str(s) for s in (trig.get("states") or [])) if kind is Kind.PR else ()
        return cls(
            kind,
            tuple(normalize_labels(trig.get("labels") or [])),
            tuple(normalize_labels(trig.get("exclude_labels") or [])),
            states or (_STATE_OPEN,),
        )

    def item_labels(self) -> Labels:
        """Labels of an item this trigger hands to its loop: the required ones plus unknown others."""
        return Labels.of(self.labels, open_ended=True)

    def match(self, effect: FlowEffect) -> Certainty | None:
        """Whether ``effect`` fires this trigger.

        Certain only if every required label is known, no excluded label can be on the item and the
        step is unconditional. An excluded label that is only *possibly* there downgrades to possible —
        it may silently block the hand-off.
        """
        if effect.kind is not self.kind or effect.action in (Action.GATE, Action.ROUTE):
            return None
        if (_STATE_CLOSED if effect.closed else _STATE_OPEN) not in self.states:
            return None
        result = Certainty.POSSIBLE if effect.conditional else Certainty.CERTAIN
        for label in self.labels:
            has = effect.labels.has(label)
            if has is None:
                return None
            if has is Certainty.POSSIBLE:
                result = Certainty.POSSIBLE
        for label in self.exclude:
            has = effect.labels.has(label)
            if has is Certainty.CERTAIN:
                return None
            if has is Certainty.POSSIBLE:
                result = Certainty.POSSIBLE
        return result


class _LoopTracker:
    """Walks one loop's steps and tracks the labels of the run's current issue and PR."""

    def __init__(self, triggers: list[Trigger]) -> None:
        self.items: dict[Kind, Labels] = {kind: Labels(open_ended=True) for kind in (Kind.ISSUE, Kind.PR)}
        for trig in triggers:  # several triggers: the item may come from any of them
            self.items[trig.kind] = trig.item_labels() if len(triggers) == 1 else Labels(open_ended=True)

    def effects(self, step: Mapping[str, Any]) -> list[FlowEffect]:
        """The effects of ``step`` (built-in or plugin); updates the tracked items."""
        stype = str(step.get("type") or "")
        conditional = any(step.get(k) for k in CONDITION_KEYS)
        handler = _BUILTIN.get(stype)
        if handler is not None:
            found = handler(self, step)
        else:
            plugin = get_step(stype)
            found = list(plugin.flow_effects(dict(step))) if plugin and plugin.flow_effects else []
        return [replace(e, conditional=e.conditional or conditional) for e in found]

    def _issue(self, step: Mapping[str, Any]) -> list[FlowEffect]:
        action = str(step.get("action") or "").strip().lower()
        kind = Kind.PR if _PR_NUMBER_VAR in str(step.get("number") or "") else Kind.ISSUE
        if action == Action.CREATE:
            created = Labels.of(step.get("labels") or [], maybe=step.get("inherit_labels") or [])
            self.items[Kind.ISSUE] = created
            return [FlowEffect(Kind.ISSUE, Action.CREATE, created)]
        current = self.items[kind]
        if action == Action.LABEL:
            current = current.remove(step.get("remove_labels") or []).add(Labels.of(step.get("labels") or []))
            self.items[kind] = current
            return [FlowEffect(kind, Action.LABEL, current)]
        if action == Action.EDIT:
            state = str(step.get("state") or "").strip().lower()
            edit = {_STATE_CLOSED: Action.CLOSE, _STATE_OPEN: Action.REOPEN}.get(state, Action.EDIT)
            return [FlowEffect(kind, edit, current)]
        if action == Action.CLOSE:
            return [FlowEffect(kind, Action.CLOSE, current)]
        return []  # list / block / invalid: no hand-off

    def _pr(self, step: Mapping[str, Any]) -> list[FlowEffect]:
        self.items[Kind.PR] = Labels.of(step.get("labels") or [])
        return [FlowEffect(Kind.PR, Action.CREATE, self.items[Kind.PR])]

    def _pr_merge(self, _step: Mapping[str, Any]) -> list[FlowEffect]:
        return [FlowEffect(Kind.PR, Action.MERGE, self.items[Kind.PR])]

    def _gate(self, _step: Mapping[str, Any]) -> list[FlowEffect]:
        return [FlowEffect(Kind.ISSUE, Action.GATE)]

    def _alert_route(self, step: Mapping[str, Any]) -> list[FlowEffect]:
        raw = step.get("routes")
        routes: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
        targets = [str(v) for v in routes.values()] + ([str(step["fallback"])] if step.get("fallback") else [])
        # Each target only fires for its category: possible, not certain.
        return [
            FlowEffect(Kind.ROUTE, Action.ROUTE, target=t, conditional=len(targets) > 1) for t in dict.fromkeys(targets)
        ]


_BUILTIN = {
    "issue": _LoopTracker._issue,
    "pr": _LoopTracker._pr,
    "pr_merge": _LoopTracker._pr_merge,
    "human_gate": _LoopTracker._gate,
    "alert_route": _LoopTracker._alert_route,
}


@dataclass
class Edge:
    """A hand-off between two nodes (several steps/labels may share it)."""

    source: str
    target: str
    kind: Kind
    certainty: Certainty
    steps: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)

    def merge(self, certainty: Certainty, step: str, labels: Iterable[str]) -> None:
        """Fold another hand-off over the same pair in (certain wins)."""
        if certainty is Certainty.CERTAIN:
            self.certainty = certainty
        self.steps = list(dict.fromkeys([*self.steps, step]))
        self.labels = list(dict.fromkeys([*self.labels, *labels]))

    def to_dict(self) -> dict[str, Any]:
        """JSON form."""
        return {
            "from": self.source,
            "to": self.target,
            "kind": self.kind.value,
            "certainty": self.certainty.value,
            "steps": self.steps,
            "labels": self.labels,
        }


@dataclass
class FlowMap:
    """Nodes (loops, entries, exits) and edges of a project's flow."""

    nodes: list[dict[str, Any]] = field(default_factory=list)
    edges: dict[tuple[str, str, Kind], Edge] = field(default_factory=dict)

    def connect(self, source: str, target: str, kind: Kind, certainty: Certainty, step: str, labels=()) -> None:
        """Add (or merge into) the edge ``source`` → ``target``."""
        key = (source, target, kind)
        if key in self.edges:
            self.edges[key].merge(certainty, step, labels)
        else:
            self.edges[key] = Edge(source, target, kind, certainty, [step], list(dict.fromkeys(labels)))

    def to_dict(self) -> dict[str, Any]:
        """JSON form for ``GET /api/projects/<name>/flow``."""
        return {"nodes": self.nodes, "edges": [e.to_dict() for e in self.edges.values()]}


def _step_label(index: int, step: Mapping[str, Any]) -> str:
    return str(step.get("name") or f"{index + 1}:{step.get('type') or '?'}")


def build_flow_map(spec: Mapping[str, Any]) -> FlowMap:
    """The flow map of an expanded project spec (see the module docstring for the rules)."""
    raw_loops = spec.get("loops")
    loops: Mapping[str, Any] = raw_loops if isinstance(raw_loops, Mapping) else {}
    triggers: dict[str, list[Trigger]] = {}
    for lname, ldef in loops.items():
        raw = ldef.get("triggers") if isinstance(ldef, Mapping) else None
        triggers[lname] = [t for t in (Trigger.from_spec(r) for r in raw or [] if isinstance(r, Mapping)) if t]
    fmap = FlowMap()
    for lname, ldef in loops.items():
        raw = ldef.get("triggers") if isinstance(ldef, Mapping) else None
        fmap.nodes.append(
            {
                "id": lname,
                "type": "loop",
                "triggers": [str(r.get("type")) for r in raw or [] if isinstance(r, Mapping)],
            }
        )
    for lname, ldef in loops.items():
        tracker = _LoopTracker(triggers[lname])
        steps = ldef.get("steps") if isinstance(ldef, Mapping) else None
        for i, step in enumerate(s for s in steps or [] if isinstance(s, Mapping)):
            for effect in tracker.effects(step):
                _place(fmap, lname, _step_label(i, step), effect, loops, triggers)
    _add_entries(fmap, triggers)
    return fmap


def _place(fmap: FlowMap, lname: str, step: str, effect: FlowEffect, loops, triggers) -> None:
    """Turn one effect into edges (to consuming loops) and exit nodes."""
    if effect.action is Action.ROUTE:
        if effect.target in loops:
            certainty = Certainty.POSSIBLE if effect.conditional else Certainty.CERTAIN
            fmap.connect(lname, effect.target, Kind.ROUTE, certainty, step)
        return
    if effect.action in EXIT_ACTIONS:
        exit_id = f"{EXIT_PREFIX}{lname}:{effect.action.value}"
        if all(n["id"] != exit_id for n in fmap.nodes):
            fmap.nodes.append({"id": exit_id, "type": "exit", "action": effect.action.value, "loop": lname})
        fmap.connect(lname, exit_id, effect.kind, Certainty.CERTAIN, step)
    for target, trigs in triggers.items():
        for trig in trigs:
            certainty = trig.match(effect)
            if certainty is not None and target != lname:
                fmap.connect(lname, target, effect.kind, certainty, step, trig.labels)


def _add_entries(fmap: FlowMap, triggers: Mapping[str, list[Trigger]]) -> None:
    """Entry nodes for issue/PR triggers no loop feeds for certain."""
    fed = {e.target for e in fmap.edges.values() if e.certainty is Certainty.CERTAIN}
    for lname, trigs in triggers.items():
        if trigs and lname not in fed:
            entry = f"{ENTRY_PREFIX}{lname}"
            fmap.nodes.append({"id": entry, "type": "entry", "loop": lname})
            for trig in trigs:
                fmap.connect(entry, lname, trig.kind, Certainty.POSSIBLE, "", trig.labels)
