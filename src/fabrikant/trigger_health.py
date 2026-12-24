"""Observable health of polling triggers (``on_issue``/``on_pr``).

A polling trigger whose hosting API rejects the credentials (HTTP 401/403) is
not merely a failed API call: the trigger is blind until the token is fixed.
This module records that outage persistently (``state/trigger-health.json``),
so ``fabrikant list`` and the web UI can show a degraded project, and the
scheduler can alert once per outage instead of once per poll.

The record is per project/loop/trigger. A successful poll clears it again.
Reads and writes are best effort: a broken state file must never stop the
scheduler from polling.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import config
from .failures import AUTH_HTTP_STATUSES
from .hosting.base import HostingRefused

_lock = threading.Lock()
log = logging.getLogger("fabrikant.trigger_health")

# Reserved top-level key of the state file: one alert per repo (ADR 0077) — the
# broken thing is the repo's credential, not each loop that stumbles over it.
REPO_ALERTS_KEY = "_repo_alerts"
# Stale-state TTL (ADR 0077): outages of removed/renamed projects end after this.
ALERT_TTL = timedelta(days=30)


@dataclass(frozen=True)
class DegradedTrigger:
    """One trigger outage: which trigger polls which repo, and why it fails.

    ``since`` is the start of the outage (shown to users); ``updated_at`` is the
    last recorded failure and bounds the stale-state TTL. Entries written before
    ``updated_at`` existed leave it empty and fall back to ``since`` for the TTL.
    """

    project: str
    loop: str
    trigger: str
    repo: str
    status: int
    since: str
    updated_at: str = ""

    def to_dict(self) -> dict:
        """JSON/API shape of the outage."""
        return asdict(self)


def state_path() -> Path:
    """Location of the persisted trigger-health state."""
    return config.STATE_DIR / "trigger-health.json"


def auth_status(error: BaseException | None) -> int | None:
    """Host status of a credential rejection, otherwise ``None``.

    Hosting adapters (including the compatibility adapter for plugin providers)
    translate a 401/403 into :class:`HostingRefused` (ADR 0076), so the normalized
    port error is the only accepted form: this module never reads a raw HTTP error.
    Only the top-level exception is classified — walking ``__cause__``/``__context__``
    would misclassify a non-auth error that merely carries a :class:`HostingRefused`
    in its context.
    """
    if isinstance(error, HostingRefused):
        return error.status if error.status in AUTH_HTTP_STATUSES else None
    return None


def _load() -> dict[str, dict]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    data = {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}
    return _prune(data)


def _last_update(raw: dict) -> str:
    """Timestamp of the last recorded failure; old entries fall back to ``since``."""
    value = raw.get("updated_at")
    if isinstance(value, str) and value:
        return value
    since = raw.get("since")
    return since if isinstance(since, str) else ""


def _prune(data: dict[str, dict]) -> dict[str, dict]:
    """Drop stale state (ADR 0077): entries not updated for the TTL are pruned.

    The TTL counts from the last recorded failure, not from ``since``: an ongoing
    outage stays one outage. The repo-alert memory is bounded by the same TTL;
    recording a failure refreshes it, so it survives while the repo keeps failing.
    """
    cutoff = (datetime.now(UTC) - ALERT_TTL).isoformat(timespec="seconds")
    out: dict[str, dict] = {}
    for k, v in data.items():
        if k == REPO_ALERTS_KEY:
            # Per-repo TTL: drop only the stale repo-alerts, keep the fresh ones (a project's
            # removal ends its alerts after the TTL, not the whole repo-alert memory).
            if isinstance(v, dict):
                out[k] = {repo: t for repo, t in v.items() if isinstance(t, str) and t > cutoff}
        elif _last_update(v) > cutoff:
            out[k] = v
    return out


def _save(data: dict[str, dict]) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)  # atomic: no half-written state after a crash


def _persist(data: dict[str, dict]) -> None:
    """Best-effort write: a broken state file must not stop the scheduler, but stays visible."""
    try:
        _save(data)
    except OSError as e:
        log.warning("trigger health state could not be written: %s", e)


def _key(project: str, loop: str, trigger: str) -> str:
    return f"{project}/{loop}/{trigger}"


def _entry(
    project: str, loop: str, trigger: str, repo: str, status: int, since: str, updated_at: str
) -> DegradedTrigger:
    return DegradedTrigger(
        project=project, loop=loop, trigger=trigger, repo=repo, status=status, since=since, updated_at=updated_at
    )


def record_failure(project: str, loop: str, trigger: str, repo: str, status: int) -> bool:
    """Record a 401/403 poll failure; return ``True`` when an alert is due.

    The broken thing is the repo's credential, not the loop: the alert is deduped
    **per repo** — the first degraded loop of an outage returns ``True`` (one alert
    for the repo), further loops return ``False`` (ADR 0077). The per-trigger entry
    is still recorded, so the UI shows every affected trigger. Repeated failures
    update ``status``, refresh ``updated_at`` and the repo-alert memory without a
    new alert, so an ongoing outage never expires while it keeps failing.
    """
    key = _key(project, loop, trigger)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    with _lock:
        data = _load()
        alerts = data.setdefault(REPO_ALERTS_KEY, {})
        new_alert = repo not in alerts
        alerts[repo] = now  # keep the alert memory alive while this repo keeps failing
        raw = data.get(key)
        if raw is not None:
            try:
                entry = DegradedTrigger(
                    project=str(raw.get("project", project)),
                    loop=str(raw.get("loop", loop)),
                    trigger=str(raw.get("trigger", trigger)),
                    repo=str(raw.get("repo", repo)),
                    status=status,
                    since=str(raw.get("since", now)),
                    updated_at=now,
                )
            except (TypeError, ValueError):
                entry = _entry(project, loop, trigger, repo, status, now, now)
            data[key] = entry.to_dict()
            _persist(data)
            return False
        data[key] = _entry(project, loop, trigger, repo, status, now, now).to_dict()
        _persist(data)
        return new_alert


def record_success(project: str, loop: str, trigger: str) -> bool:
    """Clear a trigger's outage after a successful poll; return whether it was degraded.

    When this was the last degraded trigger of its repo, the repo's alert memory is
    cleared too, so a future outage of the same repo alerts again."""
    key = _key(project, loop, trigger)
    with _lock:
        data = _load()
        if key not in data:
            return False
        repo = str(data[key].get("repo", ""))
        del data[key]
        if repo and not any(
            isinstance(v, dict) and v.get("repo") == repo for k, v in data.items() if k != REPO_ALERTS_KEY
        ):
            data.get(REPO_ALERTS_KEY, {}).pop(repo, None)
        _persist(data)
        return True


def entries(project: str | None = None) -> list[DegradedTrigger]:
    """Current outages, optionally only for one project; sorted for stable output."""
    with _lock:
        data = _load()
    out: list[DegradedTrigger] = []
    for key, raw in data.items():
        if key == REPO_ALERTS_KEY:  # repo-alert memory, not an outage entry
            continue
        try:
            entry = DegradedTrigger(
                project=str(raw["project"]),
                loop=str(raw["loop"]),
                trigger=str(raw["trigger"]),
                repo=str(raw.get("repo", "")),
                status=int(raw["status"]),
                since=str(raw.get("since", "")),
                updated_at=_last_update(raw),
            )
        except (KeyError, TypeError, ValueError):
            continue
        if project is None or entry.project == project:
            out.append(entry)
    return sorted(out, key=lambda e: (e.project, e.loop, e.trigger))


def entries_by_project() -> dict[str, list[DegradedTrigger]]:
    """Current outages grouped by project (one read of the state, not one per project)."""
    grouped: dict[str, list[DegradedTrigger]] = {}
    for entry in entries():
        grouped.setdefault(entry.project, []).append(entry)
    return grouped


def is_degraded(project: str) -> bool:
    """Whether any polling trigger of the project is currently degraded."""
    return bool(entries(project))
