"""Pause/disable per project and loop (ADR 0019).

State: `active` | `paused` | `disabled`, optionally with `until` (auto-resume).
Persisted in the store (``loop_states`` table, ADR 0034 follow-up #86 — not in the spec → survives
restarts and spec changes, and is shared by every instance on the database). Every change lands in
the store's audit trail (``loop_state_changes``: who, when, from, to, until). Legacy files
(``state/run-states.json`` / ``state/run-state-changes.jsonl``) are imported once on first use and
then renamed aside (``.migrated``) — no dual write.

- `paused`: scheduler triggers do not fire; manual runs stay allowed.
- `disabled`: like `paused`, additionally no manual runs.
- Project state beats loop state (project != active → applies to all loops).
- Running runs stay untouched; queued, not yet started runs
  are re-checked by the engine at start (triggers: paused/disabled, manual
  including resume: disabled).
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path

from . import config
from .i18n import t
from .legacy_import import import_legacy_files
from .runstore import STORE, LoopState, LoopStateChange
from .specs import load_projects

ACTIVE, PAUSED, DISABLED = "active", "paused", "disabled"
STATES = (ACTIVE, PAUSED, DISABLED)

_lock = threading.Lock()
log = logging.getLogger(__name__)
_imported: set[Path] = set()  # legacy files already imported by this process


class UnknownTargetError(ValueError):
    """Project or loop does not exist (HTTP 404 in the API)."""


def _states_path() -> Path:
    """Legacy (pre-store) states file; imported once by :func:`_ensure_imported`."""
    return config.STATE_DIR / "run-states.json"


def _audit_path() -> Path:
    """Legacy (pre-store) audit file; imported once by :func:`_ensure_imported`."""
    return config.STATE_DIR / "run-state-changes.jsonl"


def _key(project: str, loop: str | None) -> str:
    return f"{project}/{loop}" if loop else project


def _ensure_imported() -> None:
    """One-off import of the legacy JSON state/audit files into the store (see :mod:`fabrikant.legacy_import`).

    State rows are written with an atomic ``if_absent`` upsert and the audit import is serialised in the
    store (advisory lock) and keyed-idempotent, so cross-process races are harmless."""
    import_legacy_files(
        _imported, _lock, ((_states_path(), _import_legacy_states), (_audit_path(), _import_legacy_audit))
    )


def _import_legacy_states(path: Path) -> None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    for key, entry in data.items():
        if not isinstance(entry, dict) or entry.get("state") not in (PAUSED, DISABLED):
            continue
        project, _, loop = str(key).partition("/")
        if not project:
            continue  # malformed key ("" or "/loop"): skip instead of aborting the whole import
        until = entry.get("until")
        STORE.loop_state_put(
            project,
            loop or None,
            entry["state"],
            until if isinstance(until, str) or until is None else str(until),
            if_absent=True,
        )


def _legacy_change(rec: object) -> LoopStateChange | None:
    """A legacy audit record as a typed row, or None when it cannot be stored honestly: no project, or a
    ``from``/``to`` that is not a known state. Such a record is skipped — never rewritten to ``active``,
    which would fabricate history in an audit trail (a missing ``ts``/``actor`` stays empty)."""
    if not isinstance(rec, dict) or not rec.get("project"):
        return None
    old, new = rec.get("from"), rec.get("to")
    if old not in STATES or new not in STATES:
        return None
    return LoopStateChange(
        ts=str(rec.get("ts") or ""),
        actor=str(rec.get("actor") or ""),
        project=str(rec["project"]),
        loop=str(rec["loop"]) if rec.get("loop") else None,
        from_state=old,
        to_state=new,
        until=str(rec["until"]) if rec.get("until") else None,
    )


def _import_legacy_audit(path: Path) -> None:
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return
    records = []
    for line in lines:
        try:
            change = _legacy_change(json.loads(line))
        except ValueError:
            continue
        if change is not None:
            records.append(change)
    if records:
        STORE.loop_state_changes_import(records)


def _load() -> dict[str, LoopState]:
    """Reads the states (key → :class:`LoopState`); broken legacy file → empty (store is authoritative)."""
    _ensure_imported()
    return STORE.loop_states()


def _expired(entry: LoopState, now: datetime) -> bool:
    until = entry.until
    if not until:
        return False
    try:
        dt = datetime.fromisoformat(until)
    except (TypeError, ValueError):
        return False  # broken until (wrong type/format) → stays set (safer than auto-resume)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)  # like parse_until: without time zone UTC applies
    return dt <= now


def _announce(project: str, loop: str | None, old: str, new: str, until: str | None, actor: str) -> None:
    scope = _key(project, loop)
    log.info(
        "[fabrikant] State %s: %s → %s%s%s",
        scope,
        old,
        new,
        f" until {until}" if until else "",
        t("pause.by", actor=actor),
    )


def audit_entries() -> list[dict]:
    """The audit trail (who, when, from, to, until) in insertion order."""
    _ensure_imported()
    return [change.as_dict() for change in STORE.loop_state_changes()]


def parse_until(raw: str | None) -> str | None:
    """ISO 8601 timestamp → UTC ISO string; without time zone UTC applies. Must be in the future."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
    except ValueError as e:
        raise ValueError(t("pause.until_invalid_iso_8601_timestamp", raw=raw)) from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    dt = dt.astimezone(UTC)
    if dt <= config.utcnow():
        raise ValueError(t("pause.until_is_not_in_the"))
    return dt.isoformat()


def get_state(project: str, loop: str | None = None) -> dict:
    """Own (not effective) state: {"state", "until"}; expired `until` counts as active."""
    entry = _load().get(_key(project, loop))
    if not entry or _expired(entry, config.utcnow()):
        return {"state": ACTIVE, "until": None}
    return {"state": entry.state, "until": entry.until}


def effective_state(project: str, loop: str) -> str:
    """Effective state of a loop: project state beats loop state."""
    return effective_state_detail(project, loop)["state"]


def effective_state_detail(project: str, loop: str | None = None) -> dict:
    """Effective run state incl. `until` of a project (loop=None) or loop.

    Project state beats loop state (ADR 0019), so the `until` of a loop under a
    paused project is the project's resume time.
    """
    proj = get_state(project)
    if loop is None or proj["state"] != ACTIVE:
        return proj
    return get_state(project, loop)


def trigger_block_reason(project: str, loop: str) -> str | None:
    """Reason triggers must not fire for the loop (project/loop state or the server-wide switch), else None."""
    state = effective_state(project, loop)
    if state != ACTIVE:
        return state
    return PAUSED if config.triggers_paused() else None


def trigger_blocked(project: str, loop: str) -> bool:
    """True if triggers (scheduler) must not fire for the loop."""
    return trigger_block_reason(project, loop) is not None


def manual_block_reason(project: str, loop: str) -> str | None:
    """Reason if a manual run is forbidden (only `disabled`), otherwise None."""
    if effective_state(project, loop) == DISABLED:
        return t("pause.is_disabled_no_manual_runs", v1=_key(project, loop))
    return None


def set_state(
    project: str,
    loop: str | None,
    state: str,
    *,
    until: str | None = None,
    actor: str = "unknown",
    validate: bool = True,
) -> dict:
    """Sets the state of a project (loop=None) or loop; logs the change.

    ``validate=False`` skips the project/loop lookup: ``register_target`` persists the pause for a
    spec it has already validated before the project becomes visible to the scheduler.
    Raises ValueError for unknown project/loop/state or invalid `until`.
    """
    if state not in STATES:
        raise ValueError(t("pause.state_must_be_one_of", v1=", ".join(STATES)))
    if validate:
        spec = load_projects().get(project)
        if not spec or spec.get("_error"):
            raise UnknownTargetError(t("pause.unknown_project", project=project))
        if loop and loop not in (spec.get("loops") or {}):
            raise UnknownTargetError(t("pause.unknown_loop", loop=loop))
    if state == ACTIVE and until:
        raise ValueError(t("pause.until_is_only_allowed_with"))
    until_iso = parse_until(until)
    _ensure_imported()
    old = STORE.loop_state_change(project, loop, state, until=until_iso, now=config.utcnow(), actor=actor)
    _announce(project, loop, old, state, until_iso, actor)
    return {"project": project, "loop": loop, "state": state, "until": until_iso}


def resume_expired() -> list[str]:
    """Removes states with expired `until` (auto-resume) and logs them. Returns the keys."""
    _ensure_imported()
    resumed = STORE.loop_state_resume_expired(now=config.utcnow())
    for key, old_state in resumed:
        project, _, loop = key.partition("/")
        _announce(project, loop or None, old_state, ACTIVE, None, "auto-resume")
    return [key for key, _ in resumed]
