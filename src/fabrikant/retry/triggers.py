"""Retry trigger policy (ADR 0036; package module :mod:`fabrikant.retry.triggers`).

Effective retry policy per loop, canonical trigger keys, the ``on_pr`` trigger options
that shape an attempt, and the cron interval validation. Pure spec logic: must not import
``runs``/``engine``; the public names are re-exported by :mod:`fabrikant.retry_chains`.
"""

from __future__ import annotations

import contextlib
import re
from datetime import datetime, timedelta

from .. import config, cron
from ..i18n import t as _t
from .policy import RetryPolicy

#: Project setting: the bundled templates' default retry policies apply (unset = no, with a warning; yes from 0.6.0).
TEMPLATE_RETRY_KEY = "template_retry"

# Canonical trigger keys (ADR 0036, terms): stable over the lifetime
# of the job — not the id of the single tick/event/delivery.
_ISSUE_TRIGGER_RE = re.compile(r"^on_issue:#(\d+)$")
_PR_TRIGGER_RE = re.compile(r"^on_pr:#(\d+)")
_PR_UPDATE_TRIGGER_RE = re.compile(r"^on_pr:#\d+@u")
_GH_KEY_RE = re.compile(r"^(issue|pr):(.+)#(\d+)$")
_UPDATE_KEY_RE = re.compile(r"[^0-9TZ]")


# ---------------------------------------------------------------- policy resolution


def policy_for(spec: dict, loop_name: str) -> RetryPolicy | None:
    """Effective retry policy of a loop (ADR 0036, decision 1 and amendment 2026-12-24).

    A loop ``retry`` replaces the project block completely (no field merge);
    ``max: 0`` at loop level disables a project policy for the loop. Without
    either block, a bundled template's default applies if the project sets
    ``template_retry: true`` — unless the loop has a cron trigger. None = no retry. Broken blocks are spec errors (specs.py
    validates); here parsing is tolerant (None)."""
    loop = (spec.get("loops") or {}).get(loop_name) or {}
    if "retry" in loop:
        raw = loop.get("retry")
    elif spec.get("retry") is not None:
        raw = spec.get("retry")
    else:
        raw = template_default(spec, loop_name) if spec.get(TEMPLATE_RETRY_KEY) is True else None
    if raw is None:
        return None
    return RetryPolicy.parse(raw, f"loop {loop_name}.retry", [])


def template_default(spec: dict, loop_name: str) -> object | None:
    """The retry default of the loop's bundled template; None without one or with a cron trigger."""
    defaults = spec.get(config.TEMPLATE_RETRY_DEFAULTS_KEY)
    if not isinstance(defaults, dict) or _loop_triggers(spec, loop_name, "cron"):
        return None
    return defaults.get(loop_name)


def trigger_key(spec: dict, loop_name: str, trigger: str) -> str | None:
    """Canonical trigger key (ADR 0036, terms); None = no chain.

    - Cron: ``cron:<schedule id>`` (cron expression — stable across all ticks).
    - Issue: ``issue:<owner>/<repo>#<number>``.
    - PR: ``pr:<owner>/<repo>#<number>`` (head SHA is part of the trigger string,
      not part of the key).
    - Events without issue/PR/schedule reference: no key → no chain.

    The repo in the key (``repo`` of the first ``on_issue`` or
    ``on_pr`` trigger, otherwise project ``github``) is also the repo from which
    an attempt reloads the issue/PR."""
    if trigger == "cron":
        cron_expr = next((str(t["cron"]) for t in _loop_triggers(spec, loop_name, "cron") if t.get("cron")), "")
        return f"cron:{cron_expr}" if cron_expr else None
    for regex, ttype, kind in ((_ISSUE_TRIGGER_RE, "on_issue", "issue"), (_PR_TRIGGER_RE, "on_pr", "pr")):
        m = regex.match(trigger or "")
        if m:
            repo = trigger_repo(spec, loop_name, ttype)
            return f"{kind}:{repo}#{m.group(1)}" if repo else None
    return None


def key_for_record(spec: dict | None, loop_name: str, record: dict) -> str:
    """Chain key of a run ("" = no chain).

    The record field ``trigger_key`` (written at run start) wins —
    a spec change during the chain (cron expression, repo) thus does not
    orphan it. Only legacy records without the field are recomputed from ``spec``."""
    key = str(record.get("trigger_key") or "")
    if key or not spec:
        return key
    return trigger_key(spec, loop_name, str(record.get("trigger") or "")) or ""


def _loop_triggers(spec: dict, loop_name: str, ttype: str) -> list[dict]:
    """Triggers of a type of a loop, in spec order."""
    loop = (spec.get("loops") or {}).get(loop_name) or {}
    return [t for t in loop.get("triggers") or [] if isinstance(t, dict) and t.get("type") == ttype]


def _labels_match(trig: dict, present: set[str]) -> bool:
    """All required labels of ``trig`` are present and no excluded label is."""
    required = {str(x) for x in (trig.get("labels") or [])}
    excluded = {str(x) for x in (trig.get("exclude_labels") or [])}
    return required <= present and not (excluded & present)


def _triggers_for_repo(spec: dict, loop_name: str, ttype: str, repo: str) -> list[dict]:
    """Triggers of ``ttype`` that fire for ``repo`` (all triggers when ``repo`` is unknown)."""
    trigs = _loop_triggers(spec, loop_name, ttype)
    if not repo:
        return trigs
    project_repo = str(spec.get("github") or "")
    return [t for t in trigs if str(t.get("repo") or project_repo) == repo]


def trigger_labels_hold(spec: dict, loop_name: str, ttype: str, labels: list[str], *, repo: str = "") -> bool:
    """Label conditions of any ``ttype`` trigger for ``repo`` hold for an item's labels
    (``labels`` all present, no ``exclude_labels``; ADR 0036, attempt re-check)."""
    trigs = _triggers_for_repo(spec, loop_name, ttype, repo)
    present = set(labels)
    return not trigs or any(_labels_match(t, present) for t in trigs)


def trigger_skips_blocked(spec: dict, loop_name: str, repo: str = "", labels: list[str] | None = None) -> bool:
    """Does the matching ``on_issue`` trigger for ``repo`` opt into waiting for unresolved blockers?"""
    trigs = _triggers_for_repo(spec, loop_name, "on_issue", repo)
    if labels is not None:
        present = set(labels)
        trigs = [t for t in trigs if _labels_match(t, present)]
    return bool(trigs) and trigs[0].get("skip_blocked") is True


def trigger_repo(spec: dict, loop_name: str, ttype: str) -> str:
    """Repo of the first ``ttype`` trigger (trigger ``repo`` before project ``github``)."""
    trigs = _loop_triggers(spec, loop_name, ttype)
    return str((trigs[0].get("repo") if trigs else None) or spec.get("github") or "")


def pr_reconciles_per_head(spec: dict, loop_name: str) -> bool:
    """Does the (key-giving, first) ``on_pr`` trigger reconcile per head SHA (``reconcile: head``, ADR 0023)? Then a
    run is the work on one head, and a new head is new work."""
    trigs = _loop_triggers(spec, loop_name, "on_pr")
    return bool(trigs) and trigs[0].get("reconcile") == config.RECONCILE_PER_HEAD


def parse_trigger_key(trigger_key: str) -> tuple[str, str, int] | None:
    """``(kind, repo, number)`` of an item key (``issue:<repo>#<n>``, ``pr:<repo>#<n>``); ``None`` for another key."""
    m = _GH_KEY_RE.match(trigger_key or "")
    return (m.group(1), m.group(2), int(m.group(3))) if m else None


def pr_accepts_closed(spec: dict, loop_name: str) -> bool:
    """Does the (key-giving, first) ``on_pr`` trigger also fire on
    closed PRs (``states: [.., closed]``)? Then a
    closed/merged PR does not end the chain."""
    trigs = _loop_triggers(spec, loop_name, "on_pr")
    return bool(trigs) and "closed" in {str(s) for s in trigs[0].get("states") or []}


def pr_accepts_forks(spec: dict, loop_name: str) -> bool:
    """Does the (key-giving, first) ``on_pr`` trigger fire on PRs from forks (``forks: true``)?
    Otherwise a retry of a fork PR's run starts nothing, as the trigger would not."""
    trigs = _loop_triggers(spec, loop_name, "on_pr")
    return bool(trigs) and trigs[0].get("forks") is True


# ---------------------------------------------------------------- Cron interval


_cron_interval_cache: dict[str, timedelta | None] = {}
# Simulation window: the leap year 2028 (Feb 29 lies in it) plus one
# week, so year change and weekday cycle are covered as well.
_CRON_SIM_START = datetime(2028, 1, 1)
_CRON_SIM_DAYS = 366 + 7


def cron_min_interval(expr: str) -> timedelta | None:
    """Shortest distance between two ticks of a cron expression (cached).

    Same field semantics as :func:`fabrikant.cron.matches`. Instead of
    simulating minute by minute, the times of a day and the
    matching days are determined separately: the minimum is the smallest distance
    within a day or between the last tick of a day and the first
    tick of the next matching day. None if the cron is invalid or there are fewer than
    two ticks in the window (e.g. only Feb 29) — then the
    interval validation is skipped."""
    if expr not in _cron_interval_cache:
        parts = str(expr).split()
        interval = None
        if len(parts) == 5:
            # like cron_matches: invalid (also step 0) → no tick
            with contextlib.suppress(ValueError, IndexError, ZeroDivisionError):
                interval = _min_tick_gap(*parts)
        _cron_interval_cache[expr] = interval
    return _cron_interval_cache[expr]


def _min_tick_gap(f_min: str, f_hour: str, f_dom: str, f_mon: str, f_dow: str) -> timedelta | None:
    times = cron.day_times(f_min, f_hour)
    if not times:
        return None
    best = min((b - a for a, b in zip(times, times[1:], strict=False)), default=None)
    prev_last: datetime | None = None
    for i in range(_CRON_SIM_DAYS):
        day = _CRON_SIM_START + timedelta(days=i)
        if not cron.day_matches(f_dom, f_mon, f_dow, day):
            continue
        if prev_last is not None:
            gap = day + times[0] - prev_last
            best = gap if best is None else min(best, gap)
        prev_last = day + times[-1]
    return best if prev_last is not None else None


def validate_retry_cron(spec: dict, lname: str, ldef: dict, policy: RetryPolicy | None) -> tuple[list[str], list[str]]:
    """Cron interval validation (ADR 0036, decision 2).

    An actually used wait time (``delay(1..max)``) ≥ interval →
    error (the tick would be earlier than the retry); backoff values beyond
    ``max`` are never used and do not count. The whole chain (sum of the
    first ``max`` wait times) longer than the interval → warning (ticks
    are skipped)."""
    errs: list[str] = []
    warns: list[str] = []
    if policy is None:
        return errs, warns
    delays = [policy.delay(i) for i in range(1, policy.max + 1)]
    for trig in ldef.get("triggers") or []:
        if not isinstance(trig, dict) or trig.get("type") != "cron":
            continue
        interval = cron_min_interval(str(trig.get("cron") or ""))
        if interval is None:
            continue
        for value in sorted(set(delays)):
            if value >= interval:
                errs.append(f"loop {lname}: retry.backoff value {value} >= cron interval {interval}")
        total = sum(delays, timedelta(0))
        if total > interval:
            warns.append(_t("retry_chains.loop_retry_chain_longer_than", lname=lname, total=total, interval=interval))
    return errs, warns


# ---------------------------------------------------------------- attempt triggers


def _pr_update_trigger(num: int, updated_at: str) -> str:
    """Trigger string for `reconcile: updated`: ``on_pr:#N@u<compact updated_at>``
    (e.g. ``@u20261113T142820Z``); without `updated_at` the PR key ``on_pr:#N``."""
    stamp = _UPDATE_KEY_RE.sub("", updated_at)
    return f"on_pr:#{num}@u{stamp}" if stamp else f"on_pr:#{num}"


def _pr_trigger(num: int, head_sha: str = "") -> str:
    """Trigger string of an on_pr run: ``on_pr:#N`` or ``on_pr:#N@<sha>`` (ADR 0023).

    Without SHA (missing in the API response) → PR key ``on_pr:#N``; the caller
    then additionally matches it against all ``on_pr:#N@…`` records."""
    return f"on_pr:#{num}@{head_sha}" if head_sha else f"on_pr:#{num}"


def _pr_run_trigger(num: int, head_sha: str, updated_at: str, *, per_head: bool, per_update: bool) -> str:
    """Trigger string of an on_pr run per reconcile mode: per change (`updated`), per head
    (`head`, ADR 0023) or per PR. `updated` without `updated_at` keys on the head."""
    if per_update and updated_at:
        return _pr_update_trigger(num, updated_at)
    return _pr_trigger(num, head_sha if per_head or per_update else "")


def _trigger_for_key(trigger_key: str, initial_vars: dict | None = None, *, per_update: bool = False) -> str:
    """Trigger string for an attempt from the canonical key.

    PR attempts carry the current reconcile key the scheduler checks: the head SHA
    (``on_pr:#N@<sha>``, ADR 0023) or, for a run of a `reconcile: updated` loop
    (``per_update``), the observed ``updated_at`` (``on_pr:#N@u<stamp>``) — without it a
    retry on the current PR state would trigger a second run. SHA/stamp come from the
    (freshly loaded) trigger variables of the attempt."""
    m = _GH_KEY_RE.match(trigger_key)
    if m:
        kind, _repo, num = m.groups()
        if kind == "pr":
            v = initial_vars or {}
            head_sha, updated_at = str(v.get("pr_head_sha") or ""), str(v.get("pr_updated_at") or "")
            return _pr_run_trigger(int(num), head_sha, updated_at, per_head=True, per_update=per_update)
        return f"on_{kind}:#{num}"
    return "cron"


def _is_update_trigger(trigger: str) -> bool:
    """Is ``trigger`` a `reconcile: updated` key (``on_pr:#N@u<stamp>``)? A head SHA is hex,
    so ``@u`` is unambiguous."""
    return bool(_PR_UPDATE_TRIGGER_RE.match(trigger or ""))


def _dedupe_vars(trigger_key: str) -> dict | None:
    """Issue/PR reference of a key for the run claim (:func:`fabrikant.runs.dedupe_key`),
    without a GitHub lookup."""
    m = _GH_KEY_RE.match(trigger_key)
    if not m:
        return None
    kind, _repo, num = m.groups()
    return {f"{kind}_number": int(num)}
