"""Flow map: how work items travel between a project's loops (ADR 0092).

Pure analysis of an **expanded** spec: no I/O, no code host. A *producer* step changes a work item (an issue or a
pull request) — creates it, labels it, closes or merges it; a *consumer* trigger (``on_issue``/``on_pr``) accepts work
items by label and state. A flow edge joins a producer's loop to a consumer's loop when the state the step leaves
behind passes the consumer's filter, in the same repository.

Labels are tracked per loop along its steps (decision 2): the item a loop was started for carries its trigger's
labels, a created item carries exactly its ``create`` labels, and every ``label`` step adds and removes. Steps declare
their effects (:func:`step_effects`); effects of ``shell``/``agent`` steps and packaged helpers are not declared and
therefore not on the map.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .steps.pr import normalize_labels

_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .memory.model import MemoryVersion

#: The run variable naming the issue a loop works on (set by ``on_issue`` and by ``issue create``).
ISSUE_VAR = "issue_number"
#: The run variable naming the pull request a loop works on (set by ``on_pr`` and by the ``pr`` step).
PR_VAR = "pr_number"
#: ``on_pr``'s default ``states`` (docs/triggers.md).
DEFAULT_PR_STATES = ("open",)
#: The ``on_pr`` state that also covers merged pull requests.
CLOSED_STATE = "closed"
#: Trigger types that start a loop for a work item.
ITEM_TRIGGERS = {"on_issue": "issue", "on_pr": "pr"}
#: Step types that hand the run to a person rather than to a loop (besides any step with ``approval: true``).
GATE_STEP_TYPES = frozenset({"human_gate", "escalation"})
#: Ids of the shared exit nodes.
HUMAN_NODE = "exit:human"
MERGED_NODE = "exit:merged"

_VAR_REF_RE = re.compile(r"^\{(\w+)\}$")
_PLACEHOLDER_RE = re.compile(r"\{\w+\}")


class ItemKind(StrEnum):
    """What a work item is."""

    ISSUE = "issue"
    PR = "pr"


class ItemState(StrEnum):
    """The state a producer leaves a work item in."""

    OPEN = "open"
    CLOSED = "closed"
    MERGED = "merged"


class EffectOp(StrEnum):
    """What a step does to a work item, or to the run."""

    CREATE = "create"
    LABEL = "label"
    CLOSE = "close"
    MERGE = "merge"
    REOPEN = "reopen"
    STATE_CHANGE = "state_change"  # an `edit` whose state is a runtime variable: open or closed, unknown here
    ROUTE = "route"


class Certainty(StrEnum):
    """How sure a flow edge is (decision 2)."""

    CERTAIN = "certain"
    POSSIBLE = "possible"


class NodeKind(StrEnum):
    """Kinds of node on the map."""

    LOOP = "loop"
    ENTRY = "entry"  # a trigger that is not fed by a work item (manual, cron, webhook, …)
    EXTERNAL = "external"  # an item trigger no loop of the project feeds for certain
    HUMAN = "human"
    MERGED = "merged"


class EdgeKind(StrEnum):
    """Kinds of edge on the map."""

    HANDOFF = "handoff"  # a work item from a producer step to a consumer trigger
    ROUTE = "route"  # alert_route: run to run, no work item
    ENTRY = "entry"
    GATE = "gate"
    MERGE = "merge"


# ---------------------------------------------------------------- step effects


@dataclass(frozen=True)
class Effect:
    """One declared effect of a step on a work item.

    ``target`` names the run variable holding the item (``issue_number``, ``pr_number``, an ``emit`` name); empty when
    the step names a literal number (an item the map cannot follow). ``maybe`` are labels the item may get without the
    spec saying which (``inherit_labels``). ``routes`` (``ROUTE`` only) are ``(category, loop)`` pairs."""

    op: EffectOp
    item: ItemKind | None = None
    target: str = ""
    labels: tuple[str, ...] = ()
    remove: tuple[str, ...] = ()
    maybe: tuple[str, ...] = ()
    routes: tuple[tuple[str, str], ...] = ()
    #: The item may carry labels beyond the declared ones (the step reuses an existing item): the hand-off is
    #: never complete, so an excluded label we cannot rule out downgrades it to possible.
    incomplete: bool = False


def _labels(value: object) -> tuple[str, ...]:
    """A spec label field (list or ``"a,b"``) as a tuple, without empties and duplicates."""
    if value is None:
        return ()
    items: Iterable[object] = (
        value.split(",") if isinstance(value, str) else value if isinstance(value, list) else [value]
    )
    return tuple(normalize_labels(items))


def _item_ref(number: object, default_var: str = ISSUE_VAR) -> tuple[ItemKind, str]:
    """The item an ``issue`` step's ``number`` names: ``{pr_number}`` is the run's PR, ``{x}`` the issue in ``x``,
    no number the default variable, a literal number an item the map cannot follow (empty target)."""
    if number in (None, ""):
        return ItemKind.ISSUE, default_var
    m = _VAR_REF_RE.match(str(number).strip())
    if not m:
        return ItemKind.ISSUE, ""
    var = m.group(1)
    return (ItemKind.PR if var == PR_VAR else ItemKind.ISSUE), var


def _issue_effects(step: Mapping[str, Any]) -> list[Effect]:
    action = step.get("action")
    if action == "create":
        return [
            Effect(
                EffectOp.CREATE,
                ItemKind.ISSUE,
                str(step.get("emit") or ISSUE_VAR),
                _labels(step.get("labels")),
                maybe=_labels(step.get("inherit_labels")),
            )
        ]
    kind, target = _item_ref(step.get("number"))
    if action == "close":
        return [Effect(EffectOp.CLOSE, kind, target)]
    if action == "edit":
        state = str(step.get("state") or "").strip().lower()
        if state == "closed":
            # ADR 0092 decision 1: `edit` with a state change is a producer — it closes the item
            # (the edit action changes title/body/state, never labels).
            return [Effect(EffectOp.CLOSE, kind, target)]
        if state == "open":
            # Reopening an item makes it visible to open-state consumers again.
            return [Effect(EffectOp.REOPEN, kind, target)]
        if _PLACEHOLDER_RE.search(state):
            # `state: "{st}"` is substituted at runtime (steps/issue.py `_text`): it may close or reopen
            # the item — an unknown state change, a possible hand-off to either kind of consumer.
            return [Effect(EffectOp.STATE_CHANGE, kind, target)]
        return []  # a title/body-only edit changes no work-item state the map can see
    if action != "label":
        return []
    return [Effect(EffectOp.LABEL, kind, target, _labels(step.get("labels")), _labels(step.get("remove_labels")))]


def _pr_effects(step: Mapping[str, Any]) -> list[Effect]:
    # The pr step reuses an open PR of the same head branch and only adds the labels (steps/pr.py
    # duplicate-check): a reused PR may carry other labels the spec does not name.
    # The hand-off is never complete, so an excluded label we cannot rule out downgrades it to possible.
    return [Effect(EffectOp.CREATE, ItemKind.PR, PR_VAR, _labels(step.get("labels")), incomplete=True)]


def _pr_merge_effects(step: Mapping[str, Any]) -> list[Effect]:
    _, target = _item_ref(step.get("pr"), PR_VAR)
    return [Effect(EffectOp.MERGE, ItemKind.PR, target)]


def _alert_route_effects(step: Mapping[str, Any]) -> list[Effect]:
    raw = step.get("routes")
    routes: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    pairs = [(str(cat), str(loop)) for cat, loop in routes.items() if loop and loop != "none"]
    fallback = step.get("fallback")
    if fallback and fallback != "none":
        pairs.append(("*", str(fallback)))
    return [Effect(EffectOp.ROUTE, routes=tuple(pairs))] if pairs else []


#: Built-in step types with declared effects (decision 1). The others change no work item the map can see.
EffectsFn = Callable[[Mapping[str, Any]], list[Effect]]
BUILTIN_EFFECTS: dict[str, EffectsFn] = {
    "issue": _issue_effects,
    "pr": _pr_effects,
    "pr_merge": _pr_merge_effects,
    "alert_route": _alert_route_effects,
}


def step_effects(step: Mapping[str, Any]) -> list[Effect]:
    """The declared effects of ``step``: a built-in's, a plugin's ``flow_effects`` (ADR 0069), else none.

    A plugin whose ``flow_effects`` raises is logged and contributes no effects, like a broken entry point
    in the registry — a flow map must not turn the read-only viewer endpoint into a 500."""
    stype = str(step.get("type") or "")
    fn = BUILTIN_EFFECTS.get(stype)
    if fn is None:
        from .steps.registry import get_step  # local: the registry loads entry points

        plugin = get_step(stype)
        fn = plugin.flow_effects if plugin else None
    if fn is None:
        return []
    try:
        effects = fn(step)
        # Materialise and validate inside the try: a plugin returning None or non-Effect items would raise
        # later in _walk_steps/_apply and turn the viewer into a 500 — a bad return is logged and dropped,
        # like a raising one. The field shapes go too (a malformed op, route or label field would raise or
        # mis-branch downstream); a malformed effect is logged and dropped like a bad one.
        out: list[Effect] = []
        for e in effects:
            if not isinstance(e, Effect):
                _log.warning("flow_effects of step type %r returned a non-Effect %r — ignored", stype, e)
            elif not _effect_shape_ok(stype, e):
                pass  # _effect_shape_ok logged the reason
            else:
                out.append(e)
        return out
    except Exception as exc:  # noqa: BLE001 — a broken plugin must not break the flow map
        _log.warning("flow_effects of step type %r failed: %s", stype, exc)
        return []


def _effect_shape_ok(stype: str, e: Effect) -> bool:
    """Whether an :class:`Effect` from a plugin has the shapes ``_walk_steps``/``_apply`` consume; logs and
    rejects the malformed ones: validate strictly — a plain ``str`` op matches the StrEnum by equality but
    dispatches with ``is``, a ``str`` labels field iterates per character, a non-``str`` element raises in
    the placeholder search, a non-``ItemKind`` item raises at serialisation — all of them would turn the
    viewer into a 500 or a wrong map. Each field is validated independently, so one malformed field drops
    only that effect, never its valid siblings."""
    if not isinstance(e.op, EffectOp):
        _log.warning("flow_effects of step type %r returned a non-EffectOp op %r — ignored", stype, e.op)
        return False
    if e.item is not None and not isinstance(e.item, ItemKind):
        _log.warning("flow_effects of step type %r returned a non-ItemKind item %r — ignored", stype, e.item)
        return False
    if not isinstance(e.target, str):
        _log.warning("flow_effects of step type %r returned a non-str target %r — ignored", stype, e.target)
        return False
    for name in ("labels", "remove", "maybe"):
        value = getattr(e, name)
        # str/bytes are iterable (per character) and dict iterates its keys: only tuple/list qualify,
        # and every element must be a str (the placeholder search and the label set need one).
        if not isinstance(value, tuple | list) or any(not isinstance(lab, str) for lab in value):
            _log.warning("flow_effects of step type %r returned a non-str-list %s %r — ignored", stype, name, value)
            return False
    # The routes container gets the same per-field check: a non-tuple/list (e.g. 42) would raise inside
    # the validator and drop the plugin's whole return, valid siblings included.
    if not isinstance(e.routes, tuple | list):
        _log.warning("flow_effects of step type %r returned a non-list routes %r — ignored", stype, e.routes)
        return False
    for route in e.routes:
        if not (isinstance(route, tuple) and len(route) == 2 and all(isinstance(part, str) for part in route)):
            _log.warning("flow_effects of step type %r returned a non-pair route %r — ignored", stype, route)
            return False
    return True


def is_gate(step: Mapping[str, Any]) -> bool:
    """Whether ``step`` hands the run to a person (``approval: true``, ``human_gate``, ``escalation``)."""
    return step.get("approval") is True or step.get("type") in GATE_STEP_TYPES


# ---------------------------------------------------------------- producers and consumers


@dataclass(frozen=True)
class Consumer:
    """A trigger that starts a loop for a work item."""

    loop: str
    trigger: int
    item: ItemKind
    repo: str
    labels: frozenset[str]
    exclude: frozenset[str]
    states: frozenset[str]

    def accepts_state(self, state: ItemState) -> bool:
        if self.item is ItemKind.ISSUE:
            return state is ItemState.OPEN  # on_issue sees open issues only
        return (CLOSED_STATE if state is not ItemState.OPEN else state.value) in self.states


@dataclass(frozen=True)
class Handoff:
    """The state a producer step leaves a work item in.

    ``known``: labels the item surely has; ``maybe``: labels it may have (``inherit_labels``); ``complete``: no other
    labels are possible (an item this loop created). ``add_wildcards``: how many entries this step sets from a
    runtime variable — each substitutes to exactly one label, so at most that many labels can appear; ``remove_wildcard``:
    a removed entry may take any label away (only an added wildcard can make a missing required label present).
    ``state_unknown``: an ``edit`` sets the state from a runtime variable — the item ends open or closed, so a
    consumer for either state may fire, but never for certain."""

    loop: str
    step: int
    item: ItemKind
    repo: str
    known: frozenset[str]
    added: frozenset[str] = frozenset()
    removed: frozenset[str] = frozenset()
    removed_ever: frozenset[str] = frozenset()
    maybe: frozenset[str] = frozenset()
    state: ItemState = ItemState.OPEN
    new: bool = False
    complete: bool = False
    #: the loop CREATED the item, so its labels are exactly the declared ones: no unnamed label can be
    #: carried from elsewhere, and the wildcard budget bounds what a `{label}` entry can place there. A
    #: started or reused item (the loop never saw its trigger, or a `pr` step reuses an open PR) is NOT
    #: declared: it may carry labels no spec names, so a wildcard may place one required label and the
    #: item the rest (decision 2's possible case, not budget-bound). A `pr` step reuses an open PR and
    #: only adds labels, so even a PR the loop's own `pr` step created is not declared.
    declared: bool = False
    add_wildcards: int = 0
    #: wildcard labels the item may carry from this or an earlier step (each entry substitutes to one
    #: label); a carried wildcard can explain a missing label on a declared item in a later hand-off.
    wildcard_budget: int = 0
    remove_wildcard: bool = False
    state_changed: bool = False
    state_unknown: bool = False

    @property
    def wildcard(self) -> bool:
        """Whether the step sets any label from a runtime variable (never certain)."""
        return self.add_wildcards > 0 or self.remove_wildcard

    def match(self, consumer: Consumer) -> Certainty | None:
        """Whether this hand-off starts ``consumer``, and how sure that is (decision 2)."""
        if consumer.item is not self.item or consumer.repo != self.repo:
            return None
        if self.state_unknown:
            # Open or closed, never merged: a consumer for either state may fire — certainty is
            # downgraded below, because the other state may be the one the edit leaves behind.
            if not (consumer.accepts_state(ItemState.OPEN) or consumer.accepts_state(ItemState.CLOSED)):
                return None
        elif not consumer.accepts_state(self.state):
            return None
        if consumer.exclude & self.known:
            return None
        # The step must change something the consumer looks at: a new item, a required label, an excluded
        # label taken away, or a state THIS step changes. A state an earlier step (or the trigger) put the
        # item in is carried but is not a change: a label step on an already-closed item leaves the
        # filter's inputs untouched and starts nothing. Concreteness uses NET additions: the handler adds
        # first and removes afterwards (steps/issue.py `_label`), so a label in both lists ends removed
        # and is not a change towards a consumer that requires it.
        net_added = self.added - self.removed
        concrete = (
            self.new or bool(net_added & consumer.labels) or bool(self.removed & consumer.exclude) or self.state_changed
        )
        missing = consumer.labels - self.known
        if not missing:
            if not concrete:
                return None
            # A wildcard hand-off (labels from a runtime variable, or a reused item whose other labels the
            # spec does not name) is never certain. Otherwise an excluded label we cannot rule out (inherited,
            # or an unknown label of an item this loop did not create) may keep the trigger from firing:
            # the hand-off downgrades to possible. Downgrading also keeps the consumer's external entry node
            # visible (decision 3).
            if self.wildcard or self.state_unknown:
                return Certainty.POSSIBLE
            return Certainty.POSSIBLE if self._excluded_possibly_present(consumer) else Certainty.CERTAIN
        # The missing labels are reachable only when this step could put them there, or the item may
        # still carry them AND the step changes something: `maybe` (inherit_labels) is a possibility of
        # the ITEM, not a change of the STEP — an unrelated later step must not re-emit it, so the maybe
        # branch needs the concreteness guard. A remove wildcard can only take labels away, and an
        # unknown state says nothing about labels: neither makes a missing label present.
        #
        # One surely-absent set serves every branch below: `removed_ever` is net of this step (a re-added
        # label leaves `gone`, a same-step removal enters it; subtracting `net_added` keeps that true here
        # too). A surely-absent label cannot be carried from elsewhere or be a mere `maybe` — but an added
        # wildcard may re-place it, at most `add_wildcards` such labels. Labels the current step removes
        # literally are the exception: the handler adds first and removes afterwards (remove wins), so
        # its own wildcard cannot re-place them; only labels removed by an earlier step are replaceable.
        gone = self.removed_ever - net_added
        maybe = self.maybe - gone
        unrecoverable = gone & self.removed
        replaceable = gone - self.removed
        if self.wildcard_budget:
            # Each runtime-variable entry substitutes to exactly one label, so the item can carry at most
            # `wildcard_budget` labels from wildcards (including inherited wildcards and wildcards of
            # earlier steps). On an item the loop CREATED (`declared`), those are the only labels it can
            # ever carry — the budget bounds the wildcards there and nothing else can explain a missing
            # label: one wildcard never covers two missing labels. On a started or reused item the item
            # may also carry labels no spec names, so the budget is only one possibility, not the bound:
            # the last branch below covers the rest (a wildcard counts as the step's concrete change — it
            # may BE a required label). A carried wildcard is a possibility of the item, not a change of
            # this step: an unrelated later step must not re-emit it, so the branch needs the concreteness
            # guard (while this step's added wildcard still counts as a change). Only a wildcard added by
            # THIS step can re-place a label removed by an earlier step; the step's own removals can never
            # be undone by its wildcard.
            unexplained = missing - maybe - net_added
            if (
                self.declared
                and (concrete or self.add_wildcards > 0)
                and not (unexplained & unrecoverable)
                and len(unexplained) <= self.wildcard_budget
                and len(unexplained & replaceable) <= self.add_wildcards
            ):
                return Certainty.POSSIBLE
        if missing <= maybe and concrete:
            return Certainty.POSSIBLE
        # An item whose labels the step does not fully declare may carry the missing required labels from
        # elsewhere (decision 2's possible case), provided the step concretely changes something the
        # consumer looks at — or adds a wildcard, which may BE a required label while the item carries
        # the rest. Surely-absent labels are the exception: they cannot be carried, only re-placed by
        # the added wildcards, so they must fit the wildcard count; a label this step itself removes
        # cannot be re-placed at all.
        if (
            not self.declared
            and (concrete or self.add_wildcards > 0)
            and (not self.new or bool(net_added & consumer.labels) or self.add_wildcards > 0)
            and not (missing & unrecoverable)
            and len(missing & replaceable) <= self.add_wildcards
        ):
            return Certainty.POSSIBLE
        return None

    def _excluded_possibly_present(self, consumer: Consumer) -> bool:
        """Whether the item may carry a label ``consumer`` excludes, though the hand-off does not name it."""
        # Labels excluded from ``known``: the ones an earlier step of this loop took away are surely gone too.
        hidden = consumer.exclude - self.known - self.removed_ever
        if not hidden:
            return False
        # A wildcard hand-off never reaches here: match() returns POSSIBLE for it before this call.
        return bool(hidden & self.maybe) or not self.complete

    def to_dict(self) -> dict[str, Any]:
        return {
            "item": self.item.value,
            "state": self.state.value,
            "new": self.new,
            "labels": sorted(self.known),
            "maybe": sorted(self.maybe),
            "added": sorted(self.added),
            "removed": sorted(self.removed),
            "wildcard": self.wildcard,
            # The state semantics the renderer needs: a reopen, a may-close-or-reopen edit and a
            # label-with-state hand-off are not no-ops, and the text must say so.
            "state_changed": self.state_changed,
            "state_unknown": self.state_unknown,
        }


@dataclass(frozen=True)
class _Tracked:
    """A work item as a loop sees it while its steps run (see :class:`Handoff` for the fields)."""

    item: ItemKind
    known: frozenset[str] = frozenset()
    maybe: frozenset[str] = frozenset()
    complete: bool = False
    #: the loop CREATED this item, so its labels are exactly the declared ones: no unnamed label can be
    #: carried from elsewhere, and the wildcard budget bounds what a `{label}` entry can place. A started
    #: or reused item (the loop never saw its trigger, or a `pr` step reuses an open PR) is NOT declared:
    #: it may carry labels no spec names.
    declared: bool = False
    gone: frozenset[str] = frozenset()  # labels an earlier step took away: surely absent unless re-added
    state: ItemState = ItemState.OPEN  # the state an earlier step left the item in
    state_unknown: bool = False  # an earlier `edit` set the state from a runtime variable: open or closed
    wildcards: int = 0  # wildcard labels the item may carry from this or earlier steps


def _repo(raw: object, default: str) -> str:
    return (str(raw or "") or default).strip().lower()


def _state_class(state: ItemState) -> str:
    """The state family the consumer filters see: open, or closed (CLOSED and MERGED are one class for
    ``Consumer.accepts_state``, so closing a merged item is not a visible change)."""
    return "open" if state is ItemState.OPEN else "closed"


def _seq(raw: object) -> list:
    """``raw`` as an enumerable sequence for the spec's list fields (``loops``, ``triggers``, ``steps``):
    a non-list container (a number, a string, a mapping) is junk like a junk entry — skipped, never a
    ``TypeError``/``AttributeError`` that would turn the read-only viewer route into a 500."""
    return list(raw) if isinstance(raw, list | tuple) else []


def _split_placeholders(labels: Iterable[str]) -> tuple[frozenset[str], int]:
    """Literal labels, and how many entries are set from a runtime variable (``{label}``).

    The count matters: each entry substitutes to exactly one label at runtime (``steps/issue.py``
    ``_labels`` maps one list entry to one label), so a hand-off can place at most that many labels
    through its wildcards."""
    literal = frozenset(lab for lab in labels if not _PLACEHOLDER_RE.search(lab))
    return literal, sum(1 for lab in labels if _PLACEHOLDER_RE.search(lab))


def consumers_of(loop: str, ldef: Mapping[str, Any], default_repo: str) -> list[Consumer]:
    """The item triggers of ``loop``; junk triggers are skipped like junk loops and steps."""
    out = []
    for i, trig in enumerate(_seq(ldef.get("triggers"))):
        if not isinstance(trig, Mapping):
            continue
        kind = ITEM_TRIGGERS.get(str(trig.get("type")))
        if kind is None:
            continue
        states = _labels(trig.get("states")) or DEFAULT_PR_STATES
        out.append(
            Consumer(
                loop,
                i,
                ItemKind(kind),
                _repo(trig.get("repo"), default_repo),
                frozenset(_labels(trig.get("labels"))),
                frozenset(_labels(trig.get("exclude_labels"))),
                frozenset(states),
            )
        )
    return out


def _initial_items(consumers: list[Consumer]) -> dict[str, _Tracked]:
    """The item a loop was started for: the labels and state every one of its triggers of that kind agrees on."""
    items: dict[str, _Tracked] = {}
    for kind, var in ((ItemKind.ISSUE, ISSUE_VAR), (ItemKind.PR, PR_VAR)):
        of_kind = [c for c in consumers if c.item is kind]
        if not of_kind:
            continue
        label_sets = [c.labels for c in of_kind]
        known = frozenset.intersection(*label_sets)
        # A multi-trigger loop may have started for any of its triggers: the labels only some triggers
        # require are possibly on the item (they must not vanish from the picture).
        maybe = frozenset().union(*label_sets) - known
        # Labels every trigger of the kind excludes are surely absent on the started item too: seed them
        # as gone, so a later label step does not stay "possible" towards a consumer that excludes one.
        gone = frozenset.intersection(*[c.exclude for c in of_kind])
        # The state the triggers agree on: `on_issue` sees open issues only; an
        # `on_pr` trigger's `states` say which states start the loop — "closed" covers merged too. A loop
        # waiting on closed PRs must not track its item as open, or a following label step makes a
        # certain/open hand-off that cannot fire.
        if kind is ItemKind.ISSUE:
            state, state_unknown = ItemState.OPEN, False
        else:
            # Per trigger: which ItemStates can start the loop — "open" maps to OPEN, "closed" covers
            # CLOSED and MERGED (both match as closed). A loop may have started for any trigger, so the
            # possible states are the union: only when every trigger agrees is the state known.
            possible: set[ItemState] = set()
            for c in of_kind:
                if "open" in c.states:
                    possible.add(ItemState.OPEN)
                if "closed" in c.states:
                    possible |= {ItemState.CLOSED, ItemState.MERGED}
            if possible == {ItemState.OPEN}:
                state, state_unknown = ItemState.OPEN, False
            elif possible <= {ItemState.CLOSED, ItemState.MERGED}:
                # Closed or merged (both count as closed for matching): seed CLOSED.
                state, state_unknown = ItemState.CLOSED, False
            else:
                # Mixed triggers (or a states list spanning open and closed): open or closed.
                state, state_unknown = ItemState.OPEN, True
        items[var] = _Tracked(kind, known, maybe, gone=gone, state=state, state_unknown=state_unknown)
    return items


def _apply(effect: Effect, items: dict[str, _Tracked], loop: str, index: int, repo: str) -> Handoff:
    """Apply ``effect`` (not ``ROUTE``) to the loop's tracked items; the hand-off it makes."""
    kind = effect.item or ItemKind.ISSUE
    added, labels_wildcards = _split_placeholders(effect.labels)
    if effect.op is EffectOp.CREATE:
        maybe, maybe_wildcards = _split_placeholders(effect.maybe)
        # An inherited label from a runtime variable can be anything, and a reused item may carry labels the
        # spec does not name: the created/used item is then not complete. An added or inherited wildcard label
        # may BE a required label the consumer looks for, so both fold into the added-wildcard slots (only a
        # wildcard that can put a label ON the item makes a missing label reachable).
        tracked = _Tracked(
            kind,
            added,
            maybe,
            complete=not (labels_wildcards or maybe_wildcards or effect.incomplete),
            declared=not effect.incomplete,
            wildcards=labels_wildcards + maybe_wildcards,
        )
        items[effect.target] = tracked
        return Handoff(
            loop,
            index,
            kind,
            repo,
            known=added,
            added=added,
            maybe=maybe,
            new=True,
            complete=tracked.complete,
            declared=tracked.declared,
            add_wildcards=labels_wildcards + maybe_wildcards,
            wildcard_budget=tracked.wildcards,
        )
    tracked = items.get(effect.target) if effect.target else None
    if tracked is None or tracked.item is not kind:
        # An item the loop did not start or create: other labels unknown, and its state is unknown too —
        # the loop never saw the trigger that started it, so a state step (close/merge/reopen) on it is
        # always a change of the step, and a label step carries the unknown state with it.
        tracked = _Tracked(kind, state_unknown=True)
    if effect.op is EffectOp.LABEL:
        # The handler substitutes placeholders in the remove list too (steps/issue.py `_labels` on both
        # lists): a `"{label}"` there may take any label away at runtime, so it is no literal removal —
        # it folds into the hand-off's wildcard (never certain) and stays out of `gone`.
        removed, remove_wildcards = _split_placeholders(effect.remove)
        wildcard = labels_wildcards > 0 or remove_wildcards > 0
        # The issue handler adds first and removes afterwards (steps/issue.py `_label`): a label in both
        # lists ends removed, so `gone` mirrors the remove-wins of `known`; re-adding brings a removed label back.
        gone = (tracked.gone - added) | removed
        tracked = replace(
            tracked,
            known=(tracked.known | added) - removed,
            maybe=tracked.maybe - removed,
            complete=tracked.complete and not wildcard,
            gone=gone,
            wildcards=tracked.wildcards + labels_wildcards,
        )
        if effect.target:
            items[effect.target] = tracked
        return Handoff(
            loop,
            index,
            kind,
            repo,
            known=tracked.known,
            added=added,
            removed=removed,
            maybe=tracked.maybe,
            removed_ever=tracked.gone,
            # A LABEL step does not change the state: the hand-off leaves the item in the state an
            # earlier step put it in — a label after a close feeds closed-state consumers, not open ones.
            # The carried state is not a change of this step: `state_changed` stays False.
            state=tracked.state,
            state_unknown=tracked.state_unknown,
            complete=tracked.complete,
            declared=tracked.declared,
            add_wildcards=labels_wildcards,
            wildcard_budget=tracked.wildcards,
            remove_wildcard=remove_wildcards > 0,
        )
    if effect.op is EffectOp.REOPEN:
        # An edit back to ``open``: the item is open again, so open-state consumers start from this hand-off.
        # A step must change the state itself to be concrete: reopening an item an earlier step left open
        # (or an unknown state that may already be open) is not a visible change.
        changed = tracked.state_unknown or _state_class(tracked.state) != "open"
        if effect.target:
            items[effect.target] = replace(tracked, state=ItemState.OPEN, state_unknown=False)
        return Handoff(
            loop,
            index,
            kind,
            repo,
            known=tracked.known,
            maybe=tracked.maybe,
            removed_ever=tracked.gone,
            complete=tracked.complete,
            declared=tracked.declared,
            wildcard_budget=tracked.wildcards,
            state_changed=changed,
        )
    if effect.op is EffectOp.STATE_CHANGE:
        # An `edit` that sets the state from a runtime variable: the item ends open or closed — and every
        # later step of the loop inherits that unknown state. The step IS the state-setting step: whether
        # it visibly changes the state cannot be known (the variable may resolve to the state the item is
        # already in), so the hand-off stays concrete; the unknown state downgrades the certainty to
        # possible in match().
        if effect.target:
            items[effect.target] = replace(tracked, state_unknown=True)
        return Handoff(
            loop,
            index,
            kind,
            repo,
            known=tracked.known,
            maybe=tracked.maybe,
            removed_ever=tracked.gone,
            complete=tracked.complete,
            declared=tracked.declared,
            wildcard_budget=tracked.wildcards,
            state_changed=True,
            state_unknown=True,
        )
    if effect.op is EffectOp.MERGE:
        state = ItemState.MERGED
    elif effect.op is EffectOp.CLOSE:
        state = ItemState.CLOSED
    else:
        # Unreachable: the branches above cover CREATE/LABEL/REOPEN/STATE_CHANGE, _walk_steps skips ROUTE,
        # and _effect_shape_ok admits only EffectOp members. Explicit so a future op cannot silently fall
        # through to a close; the caller contains any surprise.
        raise ValueError(f"unhandled effect op: {effect.op!r}")
    # A close/merge is a state change the step itself makes — but only when the item is not already in
    # that state family: closing a closed item (or merging an already merged one) changes nothing the
    # consumer filters on. CLOSED and MERGED are one class for the state filters.
    changed = tracked.state_unknown or _state_class(tracked.state) != _state_class(state)
    if effect.target:
        items[effect.target] = replace(tracked, state=state, state_unknown=False)
    return Handoff(
        loop,
        index,
        kind,
        repo,
        known=tracked.known,
        maybe=tracked.maybe,
        removed_ever=tracked.gone,
        state=state,
        # The hand-off is concrete for closed-state consumers when the step closes/merges the item
        # itself, even when it adds no label.
        state_changed=changed,
        complete=tracked.complete,
        declared=tracked.declared,
        wildcard_budget=tracked.wildcards,
    )


# ---------------------------------------------------------------- the map


@dataclass(frozen=True)
class StepInfo:
    """A step as the drill-down shows it."""

    index: int
    type: str
    name: str
    gate: bool
    handoffs: tuple[Handoff, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "type": self.type,
            "name": self.name,
            "gate": self.gate,
            "handoffs": [h.to_dict() for h in self.handoffs],
        }


#: The node fields ``to_dict`` emits before spreading ``detail`` over them; a detail key with one of
#: these names would silently shadow the node's own value, so construction rejects the collision.
_NODE_FIELDS = frozenset({"id", "kind", "label", "loop"})


@dataclass
class FlowNode:
    """A node of the map. ``detail`` carries what the focus panel shows (loop: description, triggers, steps).

    ``detail`` keys must stay disjoint from the node fields: ``to_dict`` spreads ``detail`` over them,
    and a future key named e.g. ``label`` would otherwise shadow the node's own value unchecked.
    """

    id: str
    kind: NodeKind
    label: str
    loop: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        clash = _NODE_FIELDS.intersection(self.detail)
        if clash:
            raise ValueError(f"FlowNode detail keys collide with node fields: {sorted(clash)}")

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind.value, "label": self.label, "loop": self.loop, **self.detail}


@dataclass(frozen=True)
class FlowEdge:
    """An edge of the map. Hand-off edges are keyed by producer step and consumer trigger (decision 7)."""

    id: str
    source: str
    target: str
    kind: EdgeKind
    certainty: Certainty = Certainty.CERTAIN
    step: int | None = None
    trigger: int | None = None
    handoff: Handoff | None = None
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "target": self.target,
            "kind": self.kind.value,
            "certainty": self.certainty.value,
            "step": self.step,
            "trigger": self.trigger,
            "handoff": self.handoff.to_dict() if self.handoff else None,
            "label": self.label,
        }


@dataclass
class FlowMap:
    """The flow map of one project."""

    project: str
    nodes: dict[str, FlowNode] = field(default_factory=dict)
    edges: list[FlowEdge] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "nodes": [n.to_dict() for n in self.nodes.values()],
            "edges": [e.to_dict() for e in self.edges],
        }


def loop_node_id(loop: str) -> str:
    return f"loop:{loop}"


def _unique_edge_id(base: str, seen: dict[str, int]) -> str:
    """``base`` for its first edge, ``base#2``, ``base#3``, … for repeats.

    A step with several effects (a plugin may return more than one) can hand off to the same consumer
    trigger twice, and a route effect can repeat a ``(category, target)`` pair: both would mint the
    same edge id, which decision 7 keys edges by. The first edge keeps the plain id built-ins have
    always produced; only repeats are suffixed, so existing ids do not change."""
    count = seen.get(base, 0) + 1
    seen[base] = count
    return base if count == 1 else f"{base}#{count}"


def _trigger_summary(trig: Mapping[str, Any]) -> dict[str, Any]:
    """The trigger fields the panel shows, junk tolerant like ``consumers_of``.

    The frontend assumes list fields (labels/states/channels: spreads and joins them) and string
    fields (``cron``/``glob``/``source`` become a card sub-line sized by its length), so list fields
    go through ``_labels`` like elsewhere and a string field only passes when it actually is one —
    junk values are dropped instead of passing through raw."""
    out: dict[str, Any] = {}
    for k in ("labels", "exclude_labels", "states", "channels"):
        values = list(_labels(trig.get(k)))
        if values:
            out[k] = values
    for k in ("type", "cron", "repo", "glob", "source"):
        value = trig.get(k)
        if isinstance(value, str) and value:
            out[k] = value
    return out


def _entry_edges(fmap: FlowMap, loop: str, ldef: Mapping[str, Any]) -> None:
    for i, trig in enumerate(_seq(ldef.get("triggers"))):
        if not isinstance(trig, Mapping):
            continue  # junk triggers are skipped, like junk loops and steps
        if str(trig.get("type")) in ITEM_TRIGGERS:
            continue
        nid = f"entry:{loop}:{i}"
        fmap.nodes[nid] = FlowNode(
            nid, NodeKind.ENTRY, str(trig.get("type") or "?"), loop, {"trigger": _trigger_summary(trig)}
        )
        fmap.edges.append(FlowEdge(f"{nid}->{loop}", nid, loop_node_id(loop), EdgeKind.ENTRY, trigger=i))


def _walk_steps(
    fmap: FlowMap, loop: str, ldef: Mapping[str, Any], consumers: list[Consumer], repo: str
) -> tuple[list[StepInfo], list[Handoff]]:
    """Run the label analysis over ``loop``'s steps: the drill-down steps, the hand-offs, and gate/route/merge edges."""
    items = _initial_items(consumers)
    steps: list[StepInfo] = []
    handoffs: list[Handoff] = []
    edge_ids: dict[str, int] = {}
    src = loop_node_id(loop)
    for i, step in enumerate(_seq(ldef.get("steps"))):
        if not isinstance(step, Mapping):
            continue
        made: list[Handoff] = []
        step_repo = _repo(step.get("repo"), repo)
        for effect in step_effects(step):
            if effect.op is EffectOp.ROUTE:
                for cat, target in effect.routes:
                    fmap.edges.append(
                        FlowEdge(
                            _unique_edge_id(f"{loop}#{i}~{cat}->{target}", edge_ids),
                            src,
                            loop_node_id(target),
                            EdgeKind.ROUTE,
                            Certainty.POSSIBLE,
                            step=i,
                            label=cat,
                        )
                    )
                continue
            h = _apply(effect, items, loop, i, step_repo)
            made.append(h)
            # Only the step that MERGES exits to the merged node: a label hand-off carries the merged
            # state of an earlier merge, and attributing the exit to it would draw a second and third
            # merge edge for every label step after the merge.
            if effect.op is EffectOp.MERGE:
                fmap.edges.append(
                    FlowEdge(
                        _unique_edge_id(f"{loop}#{i}->{MERGED_NODE}", edge_ids),
                        src,
                        MERGED_NODE,
                        EdgeKind.MERGE,
                        step=i,
                    )
                )
        gate = is_gate(step)
        if gate:
            fmap.edges.append(
                FlowEdge(
                    f"{loop}#{i}->{HUMAN_NODE}", src, HUMAN_NODE, EdgeKind.GATE, step=i, label=str(step.get("type"))
                )
            )
        steps.append(StepInfo(i, str(step.get("type") or "?"), str(step.get("name") or ""), gate, tuple(made)))
        handoffs += made
    return steps, handoffs


def build_flow_map(spec: Mapping[str, Any]) -> FlowMap:
    """The flow map of an **expanded** spec (templates inlined, relay loops generated)."""
    project = str(spec.get("name") or "")
    default_repo = _repo(spec.get("github"), "")
    # A non-mapping loops value (a list, a string) would raise on .items(); junk loops/triggers/steps are
    # skipped everywhere else, so the container gets the same tolerance (validated specs make this
    # defense-in-depth, the endpoint already marks broken specs _error).
    raw_loops = spec.get("loops")
    loop_items = raw_loops.items() if isinstance(raw_loops, Mapping) else ()
    loops = {n: d for n, d in loop_items if isinstance(d, Mapping)}
    fmap = FlowMap(project)
    consumers = {n: consumers_of(n, d, default_repo) for n, d in loops.items()}
    handoffs: list[Handoff] = []
    for name, ldef in loops.items():
        steps, made = _walk_steps(fmap, name, ldef, consumers[name], default_repo)
        handoffs += made
        fmap.nodes[loop_node_id(name)] = FlowNode(
            loop_node_id(name),
            NodeKind.LOOP,
            name,
            name,
            {
                "description": str(ldef.get("description") or ""),
                "triggers": [_trigger_summary(t) for t in _seq(ldef.get("triggers")) if isinstance(t, Mapping)],
                "steps": [s.to_dict() for s in steps],
            },
        )
        _entry_edges(fmap, name, ldef)
    _handoff_edges(fmap, handoffs, [c for cs in consumers.values() for c in cs])
    _exit_nodes(fmap)
    return fmap


def _handoff_edges(fmap: FlowMap, handoffs: list[Handoff], consumers: list[Consumer]) -> None:
    """Hand-off edges, and an external entry for every consumer no hand-off feeds for certain (decision 3)."""
    fed: set[tuple[str, int]] = set()
    edge_ids: dict[str, int] = {}
    for h in handoffs:
        for c in consumers:
            certainty = h.match(c)
            if certainty is None:
                continue
            if certainty is Certainty.CERTAIN:
                fed.add((c.loop, c.trigger))
            fmap.edges.append(
                FlowEdge(
                    _unique_edge_id(f"{h.loop}#{h.step}->{c.loop}@{c.trigger}", edge_ids),
                    loop_node_id(h.loop),
                    loop_node_id(c.loop),
                    EdgeKind.HANDOFF,
                    certainty,
                    step=h.step,
                    trigger=c.trigger,
                    handoff=h,
                )
            )
    for c in consumers:
        if (c.loop, c.trigger) in fed:
            continue
        nid = f"external:{c.loop}:{c.trigger}"
        detail = {
            "item": c.item.value,
            "labels": sorted(c.labels),
            "exclude": sorted(c.exclude),
            "repo": c.repo,
            # A closed-only consumer must be distinguishable from an open one in the panel that explains
            # a missing feed.
            "states": sorted(c.states),
        }
        fmap.nodes[nid] = FlowNode(nid, NodeKind.EXTERNAL, c.item.value, c.loop, detail)
        fmap.edges.append(FlowEdge(f"{nid}->{c.loop}", nid, loop_node_id(c.loop), EdgeKind.ENTRY, trigger=c.trigger))


def _exit_nodes(fmap: FlowMap) -> None:
    """The shared exit nodes, when an edge leads there; route edges to unknown loops are dropped."""
    targets = {e.target for e in fmap.edges}
    if HUMAN_NODE in targets:
        fmap.nodes[HUMAN_NODE] = FlowNode(HUMAN_NODE, NodeKind.HUMAN, "human")
    if MERGED_NODE in targets:
        fmap.nodes[MERGED_NODE] = FlowNode(MERGED_NODE, NodeKind.MERGED, "merged")
    fmap.edges = [e for e in fmap.edges if e.target in fmap.nodes and e.source in fmap.nodes]


# ---------------------------------------------------------------- memories (decision 6)

#: Tag form of an issue reference (tags cannot hold ``#``, ADR 0079).
ISSUE_TAG_RE = re.compile(r"^issue:(\d+)$")
#: An ``epic`` scope value naming an issue: ``#123`` or ``owner/repo#123``.
ISSUE_SCOPE_RE = re.compile(r"^(?:([\w.-]+/[\w.-]+))?#(\d+)$")


class MemoryLink(StrEnum):
    """How a memory is attached: a scope binds it, a tag mentions."""

    SCOPE = "scope"
    TAG = "tag"


@dataclass(frozen=True)
class AttachedMemory:
    """A memory on the map: what the focus panel lists (never the body)."""

    memory_id: str
    kind: str
    title: str
    link: MemoryLink
    issue: str = ""  # "owner/repo#123" for memories about an issue

    def to_dict(self) -> dict[str, Any]:
        d = {"memory_id": self.memory_id, "kind": self.kind, "title": self.title, "link": self.link.value}
        if self.issue:
            d["issue"] = self.issue
        return d


@dataclass
class MemoryAttachments:
    """Memories by loop, and memories about issues."""

    loops: dict[str, list[AttachedMemory]] = field(default_factory=dict)
    issues: list[AttachedMemory] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "loops": {k: [m.to_dict() for m in v] for k, v in self.loops.items()},
            "issues": [m.to_dict() for m in self.issues],
        }


def attach_memories(memories: Iterable[MemoryVersion], loops: Iterable[str], repo: str) -> MemoryAttachments:
    """Attach active memories (``MemoryVersion``) to loops by ``loop`` scope and to issues by ``epic`` scope or an
    ``issue:<n>`` tag; ``repo`` is the project's repository for references without one (lowercased here, so
    every reference carries the same form whatever the caller passed)."""
    known = set(loops)
    repo = repo.lower()
    out = MemoryAttachments()
    for mem in memories:
        content = mem.content
        base = AttachedMemory(mem.memory_id, content.kind, content.title, MemoryLink.SCOPE)
        issues: dict[str, MemoryLink] = {}
        for scope in content.scopes:
            if scope.type == "loop" and scope.value in known:
                out.loops.setdefault(scope.value, []).append(base)
            elif scope.type == "epic" and (m := ISSUE_SCOPE_RE.match(scope.value)):
                issues[f"{(m.group(1) or repo).lower()}#{m.group(2)}"] = MemoryLink.SCOPE
        for tag in content.tags:
            if m := ISSUE_TAG_RE.match(tag):
                issues.setdefault(f"{repo}#{m.group(1)}", MemoryLink.TAG)
        out.issues += [replace(base, link=link, issue=ref) for ref, link in issues.items()]
    return out
