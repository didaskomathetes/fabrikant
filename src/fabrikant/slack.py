"""`on_slack` trigger: poll Slack channels, match signature, deduplicate (ADR 0040).

Pure logic behind a small client port (`SlackClient`); the scheduler
then starts the run via the same function as `on_issue` (`_safe_run` with
initial variables) — no separate run path. The bot token comes only from the
env variable `token_env`; it appears neither in spec, state nor logs.

`alert_text` is the message text plus the text of its blocks and attachments
(`message_text`), because integration bots often post with an empty `text`.
It is untrusted (arbitrary Slack users and bots): in `llm` steps use it only via
`untrusted: [alert_text]`, in `shell` steps only via `env:` (ADR 0008). Links in
attachments stay plain text; nothing follows them.
`alert_channel` (whitelist) and `alert_ts` (format-checked) are uncritical."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode

from . import config, httpsafe
from .i18n import t

SLACK_API = "https://slack.com/api"
DEFAULT_POLL_S = 60
HISTORY_LIMIT = 100  # messages per conversations.history call
HTTP_TIMEOUT_S = 15
SEEN_MAX = 500  # retention of the dedup history per channel
ACCEPTED_SUBTYPES = (None, "bot_message")  # Joins, edits, deletes etc. are not alerts
TRIGGER_PREFIX = "on_slack:"
VAR_TEXT, VAR_CHANNEL, VAR_TS = "alert_text", "alert_channel", "alert_ts"
ALERT_VARS = (VAR_TEXT, VAR_CHANNEL, VAR_TS)  # runtime variables of an on_slack run
SLACK_TS_RE = re.compile(r"^\d{1,12}\.\d{1,9}$")  # Slack `ts`, e.g. "1729650000.000100"
CHANNEL_ID_RE = re.compile(r"^[A-Z0-9]{2,32}$")  # Channel/DM ID, e.g. "C0123ALERTS"
# Text-bearing parts of a legacy attachment, in display order; `fallback` only if all are empty.
ATTACHMENT_TEXT_KEYS = ("pretext", "title", "title_link", "text")
# Block Kit blocks whose text is read (rich_text repeats a user's `text`, actions/images carry none).
TEXT_BLOCK_TYPES = frozenset({"header", "section", "context"})
PART_SEPARATOR = "\n"

# Scheduler thread (poll) and worker threads (mark_started) write the same
# state file; without a lock updates are lost (→ double run of a pending alert).
_state_lock = threading.Lock()
log = logging.getLogger("fabrikant.slack")


class SlackError(Exception):
    """Slack API error (without token in the text)."""


@dataclass(frozen=True)
class Alert:
    """A matching Slack message = initial variables of a run."""

    text: str
    channel: str
    ts: str

    @property
    def trigger(self) -> str:
        """Trigger string of the run record (`on_slack:<channel>:<ts>`)."""
        return f"{TRIGGER_PREFIX}{self.channel}:{self.ts}"

    def variables(self) -> dict[str, str]:
        """Initial variables (untrusted, framework §1.4)."""
        return {VAR_TEXT: self.text, VAR_CHANNEL: self.channel, VAR_TS: self.ts}


@dataclass
class History:
    """Result of a history fetch; `complete=False` = page limit reached, older ones missing."""

    messages: list[dict] = field(default_factory=list)
    complete: bool = True


class SlackClient(Protocol):
    """Port for Slack; replaced by a fake in tests."""

    def history(self, channel: str, oldest: str, *, latest: str | None, max_pages: int) -> History:
        """Messages of `channel` with `oldest` < `ts` < `latest`, newest first (like Slack).

        At most `max_pages` pages; if aborted, `complete` is False and the oldest
        messages of the range are missing."""
        ...


class WebApiClient:
    """`conversations.history` per Bot-Token (Scopes: channels:history, groups:history, im:history)."""

    def __init__(self, token: str):
        self._token = token

    def _history_page(self, channel: str, oldest: str, latest: str | None, cursor: str) -> tuple[list[dict], str]:
        params: dict[str, str | int] = {"channel": channel, "oldest": oldest, "limit": HISTORY_LIMIT}
        if latest:
            params["latest"] = latest
        if cursor:
            params["cursor"] = cursor
        url = f"{SLACK_API}/conversations.history?{urlencode(params)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._token}"})
        with httpsafe.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode())
        if not data.get("ok"):
            raise SlackError(data.get("error", t("slack.unknown_error")))
        next_cursor = str((data.get("response_metadata") or {}).get("next_cursor") or "")
        return list(data.get("messages") or []), next_cursor

    def history(self, channel: str, oldest: str, *, latest: str | None, max_pages: int) -> History:
        """Follows Slack's `next_cursor` (newest first) to the last page or `max_pages`."""
        result = History()
        cursor = ""
        for _ in range(max_pages):
            page, cursor = self._history_page(channel, oldest, latest, cursor)
            result.messages.extend(page)
            if not cursor:
                return result
        result.complete = False
        return result


def token_from_env(trig: dict) -> str:
    """Bot token from the env variable named in `token_env` (empty = not set)."""
    return os.environ.get(str(trig.get("token_env") or ""), "")


def matches(text: str, pattern: str | None) -> bool:
    """Signature match: regex search; without a pattern every message matches."""
    return pattern is None or re.search(pattern, text) is not None


def _valid_ts(value: object) -> bool:
    return isinstance(value, str) and SLACK_TS_RE.match(value) is not None


def _ts_float(value: object) -> float:
    """`ts` as a number for comparisons; invalid → 0.0."""
    return float(value) if _valid_ts(value) else 0.0  # type: ignore[arg-type]


def max_pages(trig: dict) -> int:
    """Page limit per channel and poll (`max_pages`, validated in specs)."""
    return int(float(trig.get("max_pages", config.SLACK_DEFAULT_MAX_PAGES)))  # "20"/"20.0" from `vars`


def max_alert_chars(trig: dict) -> int:
    """Length limit for `alert_text` (`max_alert_chars`, validated in specs)."""
    return int(float(trig.get("max_alert_chars", config.SLACK_DEFAULT_MAX_ALERT_CHARS)))  # "20"/"20.0" from `vars`


def cap_text(text: str, limit: int) -> str:
    """Truncate `text` to `limit` characters, with a marker including the original length."""
    if len(text) <= limit:
        return text
    return text[:limit] + t("slack.truncation_marker", total=len(text))


def _str(value: object) -> str:
    """`value` stripped if it is a string, else empty."""
    return value.strip() if isinstance(value, str) else ""


def _dicts(value: object) -> list[dict]:
    """The dict items of `value` if it is a list (Slack payloads are not trusted to be well-formed)."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _text_object(obj: object) -> str:
    """Text of a Block Kit text object (`{"type": "mrkdwn", "text": ...}`); other objects → empty."""
    return _str(obj.get("text")) if isinstance(obj, dict) else ""


def _block_parts(blocks: object) -> list[str]:
    """Texts of `header`/`section`/`context` blocks (section fields and context elements included)."""
    parts: list[str] = []
    for block in _dicts(blocks):
        if block.get("type") not in TEXT_BLOCK_TYPES:
            continue
        parts.append(_text_object(block.get("text")))
        parts.extend(_text_object(item) for item in _dicts(block.get("fields")))
        parts.extend(_text_object(item) for item in _dicts(block.get("elements")))
    return parts


def _attachment_parts(attachment: dict) -> list[str]:
    """Texts of a legacy attachment: pretext, title, link, text, `title: value` fields, blocks;
    `fallback` only when all of these are empty."""
    parts = [_str(attachment.get(key)) for key in ATTACHMENT_TEXT_KEYS]
    for fld in _dicts(attachment.get("fields")):
        title, value = _str(fld.get("title")), _str(fld.get("value"))
        parts.append(f"{title}: {value}" if title and value else title or value)
    parts.extend(_block_parts(attachment.get("blocks")))
    if not any(parts):
        parts.append(_str(attachment.get("fallback")))
    return parts


def message_text(msg: dict) -> str:
    """Alert text of a message: `text`, then its blocks, then its attachments, one part per line.

    Empty and repeated parts are dropped (bots often repeat `text` in a block). A message
    with only a `text` yields exactly that `text`, unchanged."""
    text = msg.get("text") if isinstance(msg.get("text"), str) else ""
    parts = [text, *_block_parts(msg.get("blocks"))]
    for attachment in _dicts(msg.get("attachments")):
        parts.extend(_attachment_parts(attachment))
    unique = dict.fromkeys(p for p in parts if p)
    return PART_SEPARATOR.join(unique)


def _is_alert(msg: dict, text: str) -> bool:
    return msg.get("subtype") in ACCEPTED_SUBTYPES and bool(text)


def validate_trigger(trig: dict, where: str) -> list[str]:
    """Spec validation of an `on_slack` trigger."""
    errs = []
    if "token" in trig:
        errs.append(t("slack.on_slack_token_does_not", where=where))
    if not isinstance(trig.get("token_env"), str) or not trig["token_env"]:
        errs.append(t("slack.on_slack_needs_token_env", where=where))
    chans = trig.get("channels")
    if (
        not isinstance(chans, list)
        or not chans
        or not all(isinstance(c, str) and CHANNEL_ID_RE.match(c) for c in chans)
    ):
        errs.append(t("slack.on_slack_needs_channels_non", where=where))
    pat = trig.get("pattern")
    if pat is not None:
        try:
            if not isinstance(pat, str):
                raise TypeError
            re.compile(pat)
        except (re.error, TypeError):
            errs.append(t("slack.on_slack_pattern_must_be", where=where))
    return errs


def state_path(project: str, loop: str) -> Path:
    """State file of the trigger (`state/slack/<project>__<loop>.json`)."""
    return config.STATE_DIR / "slack" / f"{project}__{loop}.json"


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def poll(
    client: SlackClient,
    trig: dict,
    path: Path,
    now_ts: str,
    *,
    include_pending: bool = False,
    defer_seen: bool = False,
) -> list[Alert]:
    """New matching alerts of all whitelist channels, oldest first.

    State per channel: `cursor` (highest seen `ts`), `pending` (alerts not yet
    successfully claimed, only with `defer_seen`) and `seen` (started
    `ts`). The first poll of a channel only sets the cursor to `now_ts` (no
    backlog run). With `defer_seen` a hit stays in `pending` until
    `mark_started` takes it over; `include_pending` returns it again on every poll
    (discarded runs are thus repeated). An error of one channel does not abort
    the others (cursor stays there).

    Page limit (`max_pages`): Slack returns newest first. If the limit is
    reached, the poll processes the delivered (newest) messages, leaves
    `cursor` and remembers the gap (`gap_latest` = oldest delivered
    `ts`, `gap_high` = newest). Follow-up polls read only the gap
    (`cursor` < ts < `gap_latest`) until it is complete; only then
    `cursor` jumps to `gap_high`. This way no message is lost. The Slack fetch runs
    outside the state lock; the results are merged into the freshly loaded
    state so parallel `mark_started` updates are not lost."""
    channels = list(dict.fromkeys(str(c) for c in trig.get("channels") or []))
    with _state_lock:
        state = _load(path)
        ranges: dict[str, tuple[str, str | None]] = {}
        for channel in channels:
            st = _channel_state(state, channel)
            if st["cursor"] is None:
                st["cursor"] = now_ts
            else:
                ranges[channel] = (st["cursor"], st.get("gap_latest"))
        _save(path, state)
    pages = max_pages(trig)
    fetched: dict[str, History] = {}
    for channel, (oldest, latest) in ranges.items():
        try:
            fetched[channel] = client.history(channel, oldest, latest=latest, max_pages=pages)
        except SlackError as e:  # Slack error code, never request details
            log.warning("on_slack poll %s failed: %s", channel, e)
        except Exception as e:
            log.warning("on_slack poll %s failed: %s", channel, type(e).__name__)
    rules = _MatchRules(pattern=trig.get("pattern"), max_chars=max_alert_chars(trig), defer_seen=defer_seen)
    alerts: list[Alert] = []
    with _state_lock:
        state = _load(path)
        for channel in ranges:
            st = _channel_state(state, channel)
            pending = _pending_alerts(st, channel)
            if include_pending:
                alerts.extend(pending.values())
            if channel not in fetched:
                continue
            alerts.extend(_merge_history(st, channel, fetched[channel], pending, rules))
        _save(path, state)
    return alerts


def _channel_state(state: dict, channel: str) -> dict:
    """Channel entry in the state (missing/broken fields normalized)."""
    st = state.get(channel)
    if not isinstance(st, dict):
        st = state[channel] = {}
    if st.get("cursor") is not None and not _valid_ts(st["cursor"]):
        st["cursor"] = None  # broken cursor → like first poll (no backlog run)
    st.setdefault("cursor", None)
    if st["cursor"] is None or not (_valid_ts(st.get("gap_latest")) and _valid_ts(st.get("gap_high"))):
        st.pop("gap_latest", None)  # gap only valid with cursor and both bounds
        st.pop("gap_high", None)
    for key in ("seen", "pending"):
        if not isinstance(st.get(key), list):
            st[key] = []
    return st


def _pending_alerts(st: dict, channel: str) -> dict[str, Alert]:
    return {
        item["ts"]: Alert(text=item["text"], channel=channel, ts=item["ts"])
        for item in st["pending"]
        if isinstance(item, dict) and _valid_ts(item.get("ts")) and isinstance(item.get("text"), str)
    }


@dataclass(frozen=True)
class _MatchRules:
    """Filter/format of a poll: signature, text limit, pending or seen mode."""

    pattern: str | None
    max_chars: int
    defer_seen: bool


def _merge_history(
    st: dict, channel: str, history: History, pending: dict[str, Alert], rules: _MatchRules
) -> list[Alert]:
    """Take fetched messages into the channel state; returns the new alerts.

    Complete fetch → `cursor` to the newest known `ts` (incl. `gap_high`),
    gap done. Page limit reached → `cursor` stays, gap up to the oldest
    delivered `ts` is remembered (see `poll`)."""
    msgs = sorted(
        (m for m in history.messages if isinstance(m, dict) and _valid_ts(m.get("ts"))),
        key=lambda m: _ts_float(m["ts"]),
    )
    alerts = [a for msg in msgs if (a := _accept(st, channel, msg, pending, rules)) is not None]
    st["seen"] = st["seen"][-SEEN_MAX:]
    newest = max([st["cursor"], st.get("gap_high"), *(m["ts"] for m in msgs)], key=_ts_float)
    if history.complete:
        st["cursor"] = newest
        st.pop("gap_latest", None)
        st.pop("gap_high", None)
    elif msgs:
        st["gap_latest"], st["gap_high"] = msgs[0]["ts"], newest
        log.warning(
            t("slack.on_slack_s_page_limit"),
            channel,
            st["cursor"],
            msgs[0]["ts"],
        )
    else:
        log.warning(t("slack.on_slack_s_page_limit_2"), channel)
    return alerts


def _accept(st: dict, channel: str, msg: dict, pending: dict[str, Alert], rules: _MatchRules) -> Alert | None:
    """Check a message and record it as an alert in `pending` or `seen` (otherwise None)."""
    ts = msg["ts"]
    if ts in st["seen"] or ts in pending:
        return None
    full = message_text(msg)
    if not _is_alert(msg, full) or not matches(full, rules.pattern):
        return None
    text = cap_text(full, rules.max_chars)
    if text != full:
        log.debug(t("slack.on_slack_s_s_alert"), channel, ts, len(full), rules.max_chars)
    alert = Alert(text=text, channel=channel, ts=ts)
    if rules.defer_seen:
        pending[ts] = alert
        st["pending"].append({"ts": ts, "text": text})
    else:
        st["seen"].append(ts)
    return alert


def mark_started(path: Path, alert: Alert) -> None:
    """Move a claimed alert from `pending` to `seen` (persistent dedup)."""
    with _state_lock:
        state = _load(path)
        st = state.get(alert.channel)
        if not isinstance(st, dict):
            return
        st["pending"] = [
            item for item in st.get("pending", []) if not isinstance(item, dict) or item.get("ts") != alert.ts
        ]
        seen = list(st.get("seen", []))
        if alert.ts not in seen:
            seen.append(alert.ts)
        st["seen"] = seen[-SEEN_MAX:]
        _save(path, state)
