"""Step plugin registry (ADR 0069).

Built-in step types are dispatched by the engine (``config.STEP_TYPES``); this registry holds
the *third-party* types. A plugin is a callable ``(ctx, step, emit) -> result`` registered under a
new type name, either by calling :func:`register_step` or through the ``fabrikant.steps`` entry-point
group (:func:`load_entry_points`). Plugins cannot shadow built-in types.

Result contract: the dict the built-in steps return — ``{"ok": bool, "summary": str, ...}``;
use ``fabrikant.sdk.ok`` / ``fabrikant.sdk.failed`` to build it.

Each step type also owns its approval-card intent text (the ``what`` line) here:
one builder per built-in type in :data:`BUILTIN_INTENTS`, an optional ``intent``
builder on plugins, and :func:`default_intent` for unknown types. All texts go
through the message catalog (``intent.*`` keys, en + de).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .. import config
from ..context import _cap, _substitute
from ..i18n import t
from ..secrets import redact_cached

if TYPE_CHECKING:
    from ..flowmap import EffectsFn

#: ``(ctx, step, emit) -> {"ok": bool, "summary": str, ...}``
StepHandler = Callable[[dict, dict, Callable[[str], None]], dict]

#: ``(step, run_ctx) -> str``: the approval-card ``what`` line for one step type.
IntentFn = Callable[[dict, "dict[str, object] | None"], str]

#: Entry-point group third-party step types register under.
ENTRY_POINT_GROUP = "fabrikant.steps"

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_log = logging.getLogger(__name__)


class StepRegistryError(ValueError):
    """Invalid registration (bad name, shadowing a built-in, duplicate, non-callable handler/intent)."""


@dataclass(frozen=True)
class StepPlugin:
    """A registered third-party step type."""

    name: str
    handler: StepHandler
    #: Optional JSON-Schema fragment validating the step mapping (e.g. its required fields).
    schema: dict[str, Any] | None = None
    #: True if the step needs the project's git worktree (loops with ``worktree: false`` reject it).
    needs_worktree: bool = False
    #: Optional ``(step) -> [flowmap.Effect]``: what the step does to issues and PRs, for the flow map (ADR 0092).
    #: Without it the step contributes no edges.
    flow_effects: EffectsFn | None = None
    #: Optional ``(step, run_ctx) -> str`` approval intent; without it the default intent is used.
    intent: IntentFn | None = None


_PLUGINS: dict[str, StepPlugin] = {}
_lock = threading.Lock()
_entry_points_loaded = False


def register_step(
    name: str,
    handler: StepHandler,
    *,
    schema: dict[str, Any] | None = None,
    needs_worktree: bool = False,
    flow_effects: EffectsFn | None = None,
    intent: IntentFn | None = None,
    replace: bool = False,
) -> None:
    """Register ``handler`` as step type ``name`` (lowercase ``[a-z][a-z0-9_]*``).

    Raises :class:`StepRegistryError` for an invalid or built-in name, a non-callable handler or
    ``intent``, or an already registered name (unless ``replace``)."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise StepRegistryError(f"invalid step type name {name!r} (expected [a-z][a-z0-9_]*)")
    if name in config.STEP_TYPES:
        raise StepRegistryError(f"step type {name!r} is built in and cannot be overridden")
    if not callable(handler):
        raise StepRegistryError(f"handler for step type {name!r} is not callable")
    if intent is not None and not callable(intent):
        raise StepRegistryError(f"intent for step type {name!r} is not callable")
    with _lock:
        if name in _PLUGINS and not replace:
            raise StepRegistryError(f"step type {name!r} is already registered")
        _PLUGINS[name] = StepPlugin(name, handler, schema, needs_worktree, flow_effects, intent)


def unregister_step(name: str) -> None:
    """Remove a plugin step type (no-op if unknown). Mainly for tests."""
    with _lock:
        _PLUGINS.pop(name, None)


def get_step(name: str) -> StepPlugin | None:
    """The plugin registered as ``name``, or ``None``. Discovers entry points on first use."""
    load_entry_points()
    return _PLUGINS.get(name)


def plugin_types() -> list[str]:
    """Names of all registered plugin step types (sorted)."""
    load_entry_points()
    return sorted(_PLUGINS)


def known_types() -> tuple[str, ...]:
    """All valid step types: built-ins followed by plugins."""
    return (*config.STEP_TYPES, *plugin_types())


def worktree_types() -> frozenset[str]:
    """Step types that need the git worktree (built-ins plus plugins that declared it)."""
    load_entry_points()
    return frozenset(config.WORKTREE_STEP_TYPES) | {p.name for p in _PLUGINS.values() if p.needs_worktree}


def load_entry_points(*, force: bool = False) -> None:
    """Discover plugins via the ``fabrikant.steps`` entry-point group (once per process unless ``force``).

    An entry point must resolve to a :data:`StepHandler`, or to a :class:`StepPlugin` for a step with
    a schema. A broken entry point is logged and skipped, never fatal."""
    global _entry_points_loaded
    with _lock:
        if _entry_points_loaded and not force:
            return
        _entry_points_loaded = True
    from importlib.metadata import entry_points

    for ep in entry_points(group=ENTRY_POINT_GROUP):
        try:
            target = ep.load()
            if isinstance(target, StepPlugin):
                register_step(
                    ep.name,
                    target.handler,
                    schema=target.schema,
                    needs_worktree=target.needs_worktree,
                    flow_effects=target.flow_effects,
                    intent=target.intent,
                    replace=True,
                )
            else:
                register_step(ep.name, target, replace=True)
        except Exception as exc:  # noqa: BLE001 — a broken plugin must not break fabrikant
            _log.warning("step entry point %r failed to load: %s", ep.name, exc)


# ---------------------------------------------------------------- approval intents
# One builder per built-in step type, next to the registry that owns the types:
# a new built-in type cannot be added to config.STEP_TYPES without its intent
# (tests assert BUILTIN_INTENTS covers STEP_TYPES). Builders are deterministic
# (no host/LLM calls; the issue preview only reads and validates the local file);
# run_ctx resolves {variables} first for the fields that decide the wording (PR
# numbers), intent_for resolves the rest.


def _intent_list(value: object) -> list[object]:
    """Spec value as a list (``labels: x`` and ``labels: [x, y]`` are both allowed)."""
    if value in (None, ""):
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _resolved_pr_number(step: dict, run_ctx: dict[str, object] | None) -> str:
    """PR number the step will act on, mirroring ``_step_pr_merge`` resolution:
    its ``pr`` field ({vars} resolved) if non-empty, else run_ctx ``pr_number``.

    ``""`` unless the result is all digits (no ``#`` accepted) — the intent then
    omits the number instead of showing an unresolved placeholder or a wrong guess."""
    raw = _substitute(str(step.get("pr") or ""), run_ctx or {}).strip()
    raw = raw or str((run_ctx or {}).get("pr_number") or "").strip()
    return raw if raw.isdigit() else ""


def _resolved_base(step: dict, run_ctx: dict[str, object] | None) -> str:
    """Base branch for steps without a ``base`` field of their own (e.g. ``pr_merge``,
    whose runtime merges into the PR's base): step ``base`` ({vars} resolved), else
    run_ctx ``base``, else ``main``. Not for ``pr`` — ``_step_pr`` ignores run_ctx ``base``."""
    base = _substitute(str(step.get("base") or ""), run_ctx or {}).strip()
    if not base or base.startswith("{"):
        base = str((run_ctx or {}).get("base") or "").strip()
    return base or "main"


def _shell_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Shell step: the (whitespace-normalized) command."""
    return t("intent.shell", cmd=" ".join(str(step.get("cmd", "")).split()))


def _agent_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Agent step: backend (connection shown without secrets) plus model when set."""
    from ..backends import agent_backend_name
    from ..connections import InvalidConnection, apply_to_step

    display = step
    with contextlib.suppress(InvalidConnection):
        display = apply_to_step(step, with_secret=False)  # display only: no decrypting
    text = t("intent.agent", backend=agent_backend_name(display) or t("intent.unset"))
    model = (display.get("model") or os.environ.get("FABRIKANT_AGENT_MODEL", "")).strip()
    if model:
        text += " · " + t("intent.agent_model", model=model)
    return text


def _git_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Git step: the requested operations (fetch/branch/commit/push)."""
    parts = []
    if step.get("fetch"):
        parts.append("fetch")
    if step.get("branch"):
        parts.append(t("intent.git_branch", branch=step["branch"]))
    if step.get("commit"):
        parts.append("commit")
    if step.get("push"):
        parts.append("push")
    return t("intent.git", parts=", ".join(parts) or t("intent.git_noop"))


def _pr_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """PR step: repository and base branch it will open against.

    Mirrors ``_step_pr``: the base is ``step['base']`` ({vars} resolved) or ``main`` —
    run_ctx ``base`` is *not* consulted, the step never reads it."""
    base = _substitute(str(step.get("base") or "main"), run_ctx or {})
    return t("intent.pr", repo=step.get("repo", ""), base=base)


def _http_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """HTTP step: method and URL."""
    return t("intent.http", method=step.get("method", "GET"), url=step.get("url", ""))


def _llm_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """LLM step: a plain LLM call."""
    return t("intent.llm")


def _review_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Review step: a cross-model review."""
    return t("intent.review")


def _pr_review_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """PR review step: the PR number it will review (resolved), plus the repo."""
    repo = step.get("repo", "")
    number = _resolved_pr_number(step, run_ctx)
    if number:
        return t("intent.pr_review_number", number=number, repo=repo)
    return t("intent.pr_review", repo=repo)


def _pr_merge_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """PR merge step: resolved PR number, base, method and repo — the engine-built,
    trustworthy part of the approval card (never only the free-text reason)."""
    method = step.get("method") or "squash"
    base = _resolved_base(step, run_ctx)
    repo = step.get("repo", "")
    number = _resolved_pr_number(step, run_ctx)
    if number:
        return t("intent.pr_merge_number", number=number, base=base, method=method, repo=repo)
    return t("intent.pr_merge", base=base, method=method, repo=repo)


class _ResolvedIntent(str):
    """Intent text already finalized: remaining ``{...}`` is literal, not a run variable."""


#: Cap for a ``create_from_file`` gate preview; ``step_run`` stores ``what`` up to 2,000 characters.
_FILE_PREVIEW_MAX_CHARS = 1_500


def _preview_title(title: str) -> str:
    """Untrusted file title on one plain line (newlines and control characters collapsed)."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in title).split())


def _issue_preview_entry(entry: Any, title: str) -> str:
    """One preview line for a validated file entry: its index, title and dependencies."""
    deps = [
        t("intent.issue_file_dep_entry", index=dep.index) if dep.index is not None else f"#{dep.issue_number}"
        for dep in entry.depends_on
    ]
    if deps:
        return t("intent.issue_file_entry_deps", index=entry.index, title=title, deps=", ".join(deps))
    return t("intent.issue_file_entry", index=entry.index, title=title)


def _issue_from_file_preview(step: dict, ctx: dict[str, object], head: str) -> str:
    """Gate-time preview of a ``create_from_file`` step: file path and structurally validated entries.

    Reads and parses the local file only — nothing is created or changed on the host. Existing
    ``#N`` dependencies are checked against the host after approval, before anything is created.
    Untrusted titles are collapsed to one line and redacted, and the preview is capped so the
    ``step_run`` request stays within its ``what`` limit and never trips the secret refusal.
    """
    from .issue import _parse_issue_file, _read_issue_file  # local: avoid an import cycle

    file = _substitute(str(step.get("file", "")), ctx)
    base = t("intent.issue_from_file", head=head, file=file)
    try:
        entries = _parse_issue_file(_read_issue_file(step, ctx))
    except ValueError as e:
        text = t("intent.issue_from_file_invalid", head=head, file=file, error=str(e))
        return _cap(redact_cached(text), _FILE_PREVIEW_MAX_CHARS)
    lines = [base, t("intent.issue_file_entries", count=len(entries))]
    lines += [_issue_preview_entry(entry, _preview_title(entry.title)) for entry in entries]
    return _cap(redact_cached("\n".join(lines)), _FILE_PREVIEW_MAX_CHARS)


def _issue_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Issue step: number + label diff, so the approver sees what changes.

    A ``create_from_file`` step also previews the structurally validated file entries (titles
    and dependencies) at gate time; an invalid file shows as invalid instead.
    """
    ctx = run_ctx or {}
    if step.get("number"):
        head = t("intent.issue_number", number=_substitute(str(step["number"]), ctx))
    else:
        head = t("intent.issue_repo", repo=_substitute(str(step.get("repo", "")), ctx))
    action = _substitute(str(step.get("action", "")), ctx)
    if action == "create_from_file":
        return _ResolvedIntent(_issue_from_file_preview(step, ctx, head))
    if action != "label":
        return _ResolvedIntent(t("intent.issue_action", head=head, action=action))
    diff = [f"+{_substitute(str(lbl), ctx)}" for lbl in _intent_list(step.get("labels"))]
    diff += [f"−{_substitute(str(lbl), ctx)}" for lbl in _intent_list(step.get("remove_labels"))]
    return _ResolvedIntent(
        t("intent.issue_labels", head=head, diff=" ".join(diff) or t("intent.issue_labels_unchanged"))
    )


def _human_gate_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Human gate step: criticality check, human approval when critical."""
    return t("engine.criticality_check_human_approval_if")


def _escalation_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Escalation step: hand over to a human, then resume."""
    return t("intent.escalation")


def _report_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Report step: where the report goes (log only by default)."""
    return t("intent.report", target=step.get("write") or t("intent.report_log_only"))


def _notify_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Notify step: a notification."""
    return t("intent.notify")


def _state_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """State step: action and key it touches."""
    return t("intent.state", action=step.get("action", ""), key=step.get("key", ""))


def _verify_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Verify step: run the verification checks."""
    return t("intent.verify")


def _alert_route_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Alert route step: route by category, naming the fallback loop when set."""
    if step.get("fallback"):
        return t("intent.alert_route_fallback", target=step["fallback"])
    return t("intent.alert_route")


def _ci_run_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """CI run step: the workflow, its ref, the repo and every input the run gets.

    Each value is a JSON string (ASCII only), so a value cannot pass for further inputs or hide characters, and the
    line is final: a ``{name}`` inside a value is sent as it is, so it is shown as it is."""
    from .ci_run import INPUTS_KEY, filled_inputs, workflow_label

    raw = step.get(INPUTS_KEY)
    sent = filled_inputs(step, run_ctx or {}) if isinstance(raw, dict) else {}
    inputs = ", ".join(f"{k}={json.dumps(v)}" for k, v in sent.items()) or "-"
    return _ResolvedIntent(
        t(
            "intent.ci_run",
            workflow=workflow_label(step),
            ref=step.get("ref"),
            repo=step.get("repo", ""),
            inputs=inputs,
        )
    )


def default_intent(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Intent for a step type without its own builder (unknown or plugin without one)."""
    return t("intent.unknown", type=step.get("type"))


#: Built-in step type → its approval intent builder. Must cover config.STEP_TYPES.
BUILTIN_INTENTS: dict[str, IntentFn] = {
    "shell": _shell_intent,
    "agent": _agent_intent,
    "git": _git_intent,
    "pr": _pr_intent,
    "http": _http_intent,
    "llm": _llm_intent,
    "review": _review_intent,
    "pr_review": _pr_review_intent,
    "pr_merge": _pr_merge_intent,
    "issue": _issue_intent,
    "human_gate": _human_gate_intent,
    "escalation": _escalation_intent,
    "report": _report_intent,
    "notify": _notify_intent,
    "state": _state_intent,
    "verify": _verify_intent,
    "alert_route": _alert_route_intent,
    "ci_run": _ci_run_intent,
}


def intent_for(step: dict, run_ctx: dict[str, object] | None = None) -> str:
    """Approval ``what`` line for ``step``: its type's builder, else plugin intent, else default.

    Deterministic from the spec — no host/LLM calls, no untrusted content.
    Remaining ``{variables}`` in the built line are resolved from ``run_ctx``
    (unknown placeholders stay unchanged)."""
    builder = BUILTIN_INTENTS.get(str(step.get("type")))
    if builder is None:
        plugin = get_step(str(step.get("type")))
        builder = plugin.intent if plugin is not None and plugin.intent is not None else default_intent
    intent = builder(step, run_ctx)
    if run_ctx and not isinstance(intent, _ResolvedIntent):
        intent = _substitute(intent, run_ctx)
    return str(intent)
