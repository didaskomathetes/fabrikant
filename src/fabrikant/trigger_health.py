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
import urllib.error
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import config
from .failures import AUTH_HTTP_STATUSES, is_auth_rejection
from .hosting.base import HostingAuthError

_lock = threading.Lock()
log = logging.getLogger("fabrikant.trigger_health")


@dataclass(frozen=True)
class DegradedTrigger:
    """One trigger outage: which trigger polls which repo, and why it fails."""

    project: str
    loop: str
    trigger: str
    repo: str
    status: int
    since: str

    def to_dict(self) -> dict:
        """JSON/API shape of the outage."""
        return asdict(self)


def state_path() -> Path:
    """Location of the persisted trigger-health state."""
    return config.STATE_DIR / "trigger-health.json"


def auth_status(error: BaseException | None, *, allow_raw_http: bool = False) -> int | None:
    """Host status of a credential rejection, otherwise ``None``.

    Hosting adapters translate a 401/403 into :class:`HostingAuthError` (ADR 0076),
    so the normalized port error is the normal path. ``allow_raw_http`` additionally
    accepts a leaked :class:`urllib.error.HTTPError`; the scheduler enables it so a
    third-party/fake provider cannot make an expired token fail silently.
    """
    while error is not None:
        if isinstance(error, HostingAuthError):
            return error.status if error.status in AUTH_HTTP_STATUSES else None
        if (
            allow_raw_http
            and isinstance(error, urllib.error.HTTPError)
            and is_auth_rejection(error.code, error.headers)
        ):
            return int(error.code)
        error = error.__cause__ or error.__context__
    return None


def _load() -> dict[str, dict]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}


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


def _entry(project: str, loop: str, trigger: str, repo: str, status: int, since: str) -> DegradedTrigger:
    return DegradedTrigger(project=project, loop=loop, trigger=trigger, repo=repo, status=status, since=since)


def record_failure(project: str, loop: str, trigger: str, repo: str, status: int) -> bool:
    """Record a 401/403 poll failure; return ``True`` only when the outage is new.

    The first failure of an outage fixes ``since`` and returns ``True`` (the
    scheduler sends one alert). Repeated failures only update ``status`` and
    return ``False``.
    """
    key = _key(project, loop, trigger)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    with _lock:
        data = _load()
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
                )
            except (TypeError, ValueError):
                entry = _entry(project, loop, trigger, repo, status, now)
            data[key] = entry.to_dict()
            _persist(data)
            return False
        data[key] = _entry(project, loop, trigger, repo, status, now).to_dict()
        _persist(data)
        return True


def record_success(project: str, loop: str, trigger: str) -> bool:
    """Clear a trigger's outage after a successful poll; return whether it was degraded."""
    key = _key(project, loop, trigger)
    with _lock:
        data = _load()
        if key not in data:
            return False
        del data[key]
        _persist(data)
        return True


def entries(project: str | None = None) -> list[DegradedTrigger]:
    """Current outages, optionally only for one project; sorted for stable output."""
    with _lock:
        data = _load()
    out: list[DegradedTrigger] = []
    for raw in data.values():
        try:
            entry = DegradedTrigger(
                project=str(raw["project"]),
                loop=str(raw["loop"]),
                trigger=str(raw["trigger"]),
                repo=str(raw.get("repo", "")),
                status=int(raw["status"]),
                since=str(raw.get("since", "")),
            )
        except (KeyError, TypeError, ValueError):
            continue
        if project is None or entry.project == project:
            out.append(entry)
    return sorted(out, key=lambda e: (e.project, e.loop, e.trigger))


def is_degraded(project: str) -> bool:
    """Whether any polling trigger of the project is currently degraded."""
    return bool(entries(project))
