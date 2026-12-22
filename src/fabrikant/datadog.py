"""`on_alert` with `source: datadog`: poll Datadog monitors, one run per triggered transition (ADR 0045).

Pure logic behind a small client port (`MonitorClient`), like `slack.py`; the scheduler starts the runs through the
shared start function. A transition is a new `last_triggered_ts` of a monitor group, never the current state: an alert
that fired and recovered between two polls still starts its run. Datadog keeps only the latest trigger per group, so
several triggers of one group between two polls give one run.

The token comes only from the env variable `token_env` and goes only to the Datadog site chosen from `SITES`: requests
follow no redirects. Neither the token nor response bodies are logged. Monitor names, messages, tags and groups are
untrusted text (framework §1.4): in `llm` steps only via `untrusted:`, in `shell` steps only via `env:` (ADR 0008)."""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from . import alerts, config, httpsafe, jsonstate
from .failures import AUTH_HTTP_STATUSES
from .i18n import t

#: Datadog sites a spec may name; the token is sent nowhere else.
SITES = (
    "datadoghq.com",
    "us3.datadoghq.com",
    "us5.datadoghq.com",
    "datadoghq.eu",
    "ap1.datadoghq.com",
    "ap2.datadoghq.com",
    "uk1.datadoghq.com",
    "ddog-gov.com",
    "us2.ddog-gov.com",
)
#: Web app host for every site in `SITES` (Datadog's site table): monitor links use these.
WEB_HOSTS = {
    "datadoghq.com": "app.datadoghq.com",
    "us3.datadoghq.com": "us3.datadoghq.com",
    "us5.datadoghq.com": "us5.datadoghq.com",
    "datadoghq.eu": "app.datadoghq.eu",
    "ap1.datadoghq.com": "ap1.datadoghq.com",
    "ap2.datadoghq.com": "ap2.datadoghq.com",
    "uk1.datadoghq.com": "uk1.datadoghq.com",
    "ddog-gov.com": "app.ddog-gov.com",
    "us2.ddog-gov.com": "us2.ddog-gov.com",
}
DEFAULT_SITE = "datadoghq.com"
DEFAULT_POLL_S = 60
HTTP_TIMEOUT_S = 15
#: Remembered groups per monitor; beyond it the oldest are folded into the monitor's `since`.
GROUPS_MAX = 5000
TRIGGER_PREFIX = f"{alerts.TRIGGER_TYPE}:{alerts.SOURCE_DATADOG}:"
VAR_MONITOR_ID, VAR_GROUP, VAR_TRIGGERED_AT = "alert_monitor_id", "alert_group", "alert_triggered_at"
SERVICE_TAG = "service:"
MONITOR_ID_RE = re.compile(r"^[1-9][0-9]{0,18}$")
_GROUP_HASH_LEN = 12
_NEXT_KEY = "next"  # state: monitor the next poll starts with (budget cut)
_MONITORS_KEY = "monitors"

# The scheduler (poll) and worker threads (mark_started) write the same state file.
_state_lock = threading.Lock()
log = logging.getLogger("fabrikant.datadog")


class DatadogError(Exception):
    """A failed request; the text names only the status or the kind of error, never the token or the response."""

    def __init__(self, reason: str, status: int | None = None):
        super().__init__(reason)
        self.status = status

    @property
    def refused(self) -> bool:
        """Whether Datadog rejected the credentials (HTTP 401/403)."""
        return self.status in AUTH_HTTP_STATUSES


@dataclass(frozen=True)
class Transition:
    """One trigger of a monitor group = the initial variables of one run."""

    monitor_id: str
    group: str
    triggered_at: int
    variables: dict[str, str]

    @property
    def trigger(self) -> str:
        """Trigger string of the run record; the group is untrusted text, so only its hash goes in."""
        digest = hashlib.sha256(self.group.encode()).hexdigest()[:_GROUP_HASH_LEN]
        return f"{TRIGGER_PREFIX}{self.monitor_id}:{self.triggered_at}:{digest}"

    def to_state(self) -> dict:
        """Entry of the state's `pending` list."""
        return {"group": self.group, "triggered_at": self.triggered_at, "variables": self.variables}

    @classmethod
    def from_state(cls, monitor_id: str, raw: object) -> Transition | None:
        """Read back `to_state`; malformed entries → None."""
        if not isinstance(raw, dict):
            return None
        group, at, variables = raw.get("group"), _epoch(raw.get("triggered_at")), raw.get("variables")
        if not isinstance(group, str) or at is None or not isinstance(variables, dict):
            return None
        return cls(monitor_id, group, at, {str(k): str(v) for k, v in variables.items()})


@dataclass
class PollResult:
    """Outcome of a poll: transitions without a run yet (oldest first) and what the requests said."""

    transitions: list[Transition] = field(default_factory=list)
    refused: int | None = None  # 401/403 of at least one monitor
    succeeded: bool = False  # at least one monitor was read


class MonitorClient(Protocol):
    """Port for Datadog; replaced by a fake in tests."""

    def monitor(self, monitor_id: str) -> dict:
        """The monitor with the state of all its groups; `DatadogError` if it cannot be read."""
        ...


class ApiClient:
    """`GET /api/v1/monitor/{id}?group_states=all` with a personal or service access token."""

    def __init__(self, token: str, site: str):
        if site not in SITES:  # also checked at spec load; here it guards the token
            raise ValueError("unknown Datadog site")
        self._token = token
        self._base = f"https://api.{site}/api/v1/monitor"

    def monitor(self, monitor_id: str) -> dict:
        """See `MonitorClient.monitor`. A response cut off mid-body or not JSON is an error like a network one."""
        req = urllib.request.Request(
            f"{self._base}/{monitor_id}?group_states=all",
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
        )
        try:
            with httpsafe.urlopen_no_redirect(req, timeout=HTTP_TIMEOUT_S) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            e.close()
            raise DatadogError(f"HTTP {e.code}", e.code) from None
        except (OSError, http.client.HTTPException, ValueError) as e:  # IncompleteRead is no OSError
            raise DatadogError(type(e).__name__) from None
        if not isinstance(data, dict):
            raise DatadogError("unexpected response")
        return data


def is_datadog(trig: dict) -> bool:
    """Whether a trigger polls Datadog."""
    return trig.get("type") == alerts.TRIGGER_TYPE and trig.get("source") == alerts.SOURCE_DATADOG


def token_from_env(trig: dict) -> str:
    """Token from the env variable named in `token_env` (empty = not set)."""
    return os.environ.get(str(trig.get("token_env") or ""), "")


def site_of(trig: dict) -> str:
    """The trigger's Datadog site."""
    return str(trig.get("site") or DEFAULT_SITE)


def monitor_ids(trig: dict) -> list[str]:
    """The allowlisted monitor ids, without duplicates."""
    return list(dict.fromkeys(str(m) for m in trig.get("monitors") or []))


def _valid_monitor_id(value: object) -> bool:
    return isinstance(value, (int, str)) and not isinstance(value, bool) and bool(MONITOR_ID_RE.match(str(value)))


def validate_trigger(trig: dict, where: str) -> list[str]:
    """Spec validation of an `on_alert` trigger with `source: datadog`."""
    errs = []
    if "token" in trig:
        errs.append(t("datadog.token_not_in_spec", where=where))
    if not isinstance(trig.get("token_env"), str) or not trig["token_env"]:
        errs.append(t("datadog.needs_token_env", where=where))
    monitors = trig.get("monitors")
    if not isinstance(monitors, list) or not monitors or not all(_valid_monitor_id(m) for m in monitors):
        errs.append(t("datadog.needs_monitors", where=where))
    if site_of(trig) not in SITES:
        errs.append(t("datadog.unknown_site", where=where, sites=", ".join(SITES)))
    push_only = [key for key in ("secret_env", "replay_protection") if key in trig]
    if push_only:
        errs.append(t("datadog.push_only_keys", where=where, keys=", ".join(push_only)))
    return errs


def validate_loop(triggers: list, where: str) -> list[str]:
    """At most one Datadog trigger per loop: its poll state and health entry are per loop."""
    count = sum(1 for trig in triggers if isinstance(trig, dict) and is_datadog(trig))
    return [t("datadog.one_trigger_per_loop", where=where)] if count > 1 else []


def state_path(project: str, loop: str) -> Path:
    """State file of the trigger (`state/datadog/<project>__<loop>.json`)."""
    return config.STATE_DIR / alerts.SOURCE_DATADOG / f"{project}__{loop}.json"


def forget(path: Path) -> None:
    """Drop the state of a paused loop: the first poll after the resume is like the first one ever (no burst)."""
    with _state_lock:
        path.unlink(missing_ok=True)


def _epoch(value: object) -> int | None:
    """A positive epoch in seconds, else None (Datadog sends null for a group that never triggered)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < float("inf"):
        return None
    return int(value)


def _str(value: object) -> str:
    """Untrusted text as an env-safe string (NUL would break the start of a `shell` step)."""
    return value.replace("\x00", "").strip() if isinstance(value, str) else ""


def _triggered_groups(monitor: dict) -> dict[str, tuple[int, str]]:
    """Group → (`last_triggered_ts`, current status) of every group that ever triggered.

    An ungrouped monitor has one group (`total`, or `*` for a composite one); a monitor without recent activity may
    have none."""
    state = monitor.get("state")
    groups = state.get("groups") if isinstance(state, dict) else None
    out: dict[str, tuple[int, str]] = {}
    for name, raw in (groups if isinstance(groups, dict) else {}).items():
        at = _epoch(raw.get("last_triggered_ts")) if isinstance(raw, dict) else None
        if at is not None:
            out[str(name)] = (at, _str(raw.get("status")))
    return out


def _service(monitor: dict, group: str) -> str:
    """Value of the `service:` tag of the group, else of the monitor."""
    tags = monitor.get("tags")
    candidates = [*group.split(","), *(tags if isinstance(tags, list) else [])]
    return next((s[len(SERVICE_TAG) :] for c in candidates if (s := _str(c)).startswith(SERVICE_TAG)), "")


def _monitor_url(site: str, monitor_id: str) -> str:
    """Monitor page in the web app (explicit site → web host mapping, no host heuristic)."""
    return f"https://{WEB_HOSTS[site]}/monitors/{monitor_id}"


def _transition(monitor: dict, monitor_id: str, group: str, at: int, status: str, site: str) -> Transition:
    name = _str(group)
    alert = alerts.Alert(
        source=alerts.SOURCE_DATADOG,
        title=_str(monitor.get("name")),
        message=_str(monitor.get("message")),
        level=status,
        service=_service(monitor, name),
        url=_monitor_url(site, monitor_id),
    )
    extra = {VAR_MONITOR_ID: monitor_id, VAR_GROUP: name[: alerts.MAX_FIELD], VAR_TRIGGERED_AT: str(at)}
    return Transition(monitor_id, group, at, {**alert.to_vars(), **extra})


def _newest_per_group(pending: list[Transition]) -> list[Transition]:
    """Keep at most the newest pending transition per monitor group.

    While starts are rejected (lock, limit), only the group's latest trigger waits; an older one would otherwise
    start as a burst once capacity returns. Oldest first."""
    newest: dict[str, Transition] = {}
    for tr in pending:
        previous = newest.get(tr.group)
        if previous is None or tr.triggered_at >= previous.triggered_at:
            newest[tr.group] = tr
    return sorted(newest.values(), key=lambda tr: tr.triggered_at)


@dataclass
class _MonitorState:
    """State of one monitor: `groups` = last handled trigger per group; a group not listed there is new and counts
    only triggers after `since`; `pending` = transitions whose run has not started yet (newest per group)."""

    since: int
    groups: dict[str, int] = field(default_factory=dict)
    pending: list[Transition] = field(default_factory=list)

    @classmethod
    def load(cls, monitor_id: str, raw: object) -> _MonitorState | None:
        """The stored entry; missing or broken → None (= first poll, no backlog run)."""
        if not isinstance(raw, dict) or (since := _epoch(raw.get("since"))) is None:
            return None
        groups = raw.get("groups")
        pending = raw.get("pending")
        return cls(
            since=since,
            groups={g: at for g, v in (groups if isinstance(groups, dict) else {}).items() if (at := _epoch(v))},
            pending=_newest_per_group(
                [
                    tr
                    for item in (pending if isinstance(pending, list) else [])
                    if (tr := Transition.from_state(monitor_id, item)) is not None
                ]
            ),
        )

    def to_dict(self) -> dict:
        """JSON shape of the entry."""
        return {"since": self.since, "groups": self.groups, "pending": [tr.to_state() for tr in self.pending]}

    def observe(self, monitor: dict, monitor_id: str, site: str) -> None:
        """Add every trigger newer than the last handled one of its group to `pending`."""
        added: list[Transition] = []
        for group, (at, status) in _triggered_groups(monitor).items():
            if at > self.groups.get(group, self.since):
                added.append(_transition(monitor, monitor_id, group, at, status, site))
                self.groups[group] = at
        if added:
            self.pending = _newest_per_group([*self.pending, *added])
        self._prune()

    def _prune(self) -> None:
        """Bound `groups`: raising `since` to the newest dropped trigger keeps the dropped ones handled."""
        excess = sorted(self.groups, key=self.groups.__getitem__)[: max(0, len(self.groups) - GROUPS_MAX)]
        for group in excess:
            self.since = max(self.since, self.groups.pop(group))


def _first_poll(monitor: dict, now: int) -> _MonitorState:
    """Baseline: whatever triggered so far is handled."""
    state = _MonitorState(since=now, groups={g: at for g, (at, _) in _triggered_groups(monitor).items()})
    state._prune()
    return state


def _fetch(client: MonitorClient, ids: list[str], result: PollResult) -> tuple[dict[str, dict], str | None]:
    """Read the monitors within `config.POLL_BUDGET_S`; returns them and the monitor the next poll starts with.

    A failed monitor does not stop the others; its state stays as it is, so the next poll catches up."""
    fetched: dict[str, dict] = {}
    started = time.monotonic()
    for monitor_id in ids:
        if time.monotonic() - started >= config.POLL_BUDGET_S:
            log.warning("on_alert datadog: poll budget used up, monitor %s follows in the next poll", monitor_id)
            return fetched, monitor_id
        try:
            fetched[monitor_id] = client.monitor(monitor_id)
        except DatadogError as e:
            log.warning("on_alert datadog: monitor %s not read: %s", monitor_id, e)
            if e.refused:
                result.refused = e.status
    return fetched, None


def poll(client: MonitorClient, trig: dict, path: Path, now: float) -> PollResult:
    """Read the allowlisted monitors and return all transitions whose run has not started yet, oldest first.

    New transitions are stored as `pending` before they are returned and stay so until `mark_started`, so a run that
    is rejected (limit, lock) or a crash repeats them on the next poll. The first poll of a monitor only records what
    triggered so far. The requests run outside the state lock; their result is merged into the freshly loaded state,
    so parallel `mark_started` updates are not lost."""
    ids = monitor_ids(trig)
    site = site_of(trig)
    resume_at = jsonstate.load(path).get(_NEXT_KEY)
    first = ids.index(resume_at) if resume_at in ids else 0
    result = PollResult()
    fetched, next_id = _fetch(client, ids[first:] + ids[:first], result)
    result.succeeded = bool(fetched)
    with _state_lock:
        stored = _stored_monitors(jsonstate.load(path))
        states: dict[str, dict] = {}  # monitors no longer allowlisted are dropped
        for monitor_id in ids:
            state = _MonitorState.load(monitor_id, stored.get(monitor_id))
            if monitor_id in fetched:
                if state is None:
                    state = _first_poll(fetched[monitor_id], int(now))
                else:
                    state.observe(fetched[monitor_id], monitor_id, site)
            if state is not None:
                result.transitions += state.pending
                states[monitor_id] = state.to_dict()
        jsonstate.save(path, {_MONITORS_KEY: states, **({_NEXT_KEY: next_id} if next_id else {})})
    result.transitions.sort(key=lambda tr: tr.triggered_at)
    return result


def _stored_monitors(data: dict) -> dict:
    monitors = data.get(_MONITORS_KEY)
    return monitors if isinstance(monitors, dict) else {}


def mark_started(path: Path, transition: Transition) -> None:
    """Remove a transition from `pending` once its run is claimed (`groups` already keeps it handled)."""
    with _state_lock:
        data = jsonstate.load(path)
        state = _MonitorState.load(transition.monitor_id, _stored_monitors(data).get(transition.monitor_id))
        if state is None:  # paused (state dropped) or removed from the allowlist meanwhile
            return
        state.pending = [tr for tr in state.pending if tr.trigger != transition.trigger]
        data[_MONITORS_KEY][transition.monitor_id] = state.to_dict()
        jsonstate.save(path, data)
