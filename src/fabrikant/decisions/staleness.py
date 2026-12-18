"""Staleness of pending decision requests: detected, stored and acted on in one place (ADR 0078, decisions 1 and 6;
issue #378).

A pending request whose subject no longer applies — a ``git_push`` whose branch moved, a ``step_run`` whose pull
request was merged or whose head moved, a ``spec_change`` whose spec file changed — becomes ``stale``: a
compare-and-set from ``pending`` that stores the reason (``result``) and the time (``decided_at``). Its waiting run is
woken once and ends (:func:`~fabrikant.decisions.step_run.ends_run`), so the loop's next trigger redoes the work on
the new state. A stale request can never be approved.

Three places detect it, all through :func:`check`:

- the detail read of a request (the inbox page, ``fabrikant requests show``);
- a response: an approval of a request that turns out stale records ``stale``, not the approval;
- the server's periodic reconcile (:func:`reconcile_pending`), beside the ``human_input`` escalation reconcile.

A check that cannot be made (the code host does not answer) is *unknown*, never stale: the request stays pending,
and an approval is refused until the check succeeds (:class:`~fabrikant.decisions.model.StaleCheckFailed`).

Host lookups made inside :func:`host_lookups` are cached for that block (:func:`cached`): the reconcile asks the
host once per item and branch per poll, however many requests share them — an error included, so an unreachable
host costs one call per poll.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Hashable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar

from ..i18n import t
from ..runmodel import DecisionStatus
from ..secrets import _redact
from . import store as _store
from .kinds import get_kind
from .model import DecisionError, DecisionRequest

log = logging.getLogger("fabrikant.decisions")

#: ``decided_by`` of a request that went stale: fabrikant found it, no human decided it.
STALE_ACTOR = "system:stale-check"
#: At most this many pending requests are checked per reconcile (oldest first); the rest wait for the next poll.
RECONCILE_MAX_REQUESTS = 400
REASON_MAX_CHARS = 2_000

T = TypeVar("T")
Waker = Callable[[DecisionRequest], None]

_CACHE: ContextVar[dict[Hashable, Any] | None] = ContextVar("fabrikant_stale_host_cache", default=None)


@contextlib.contextmanager
def host_lookups() -> Iterator[None]:
    """Cache host lookups (:func:`cached`) until the block ends: one poll of the reconcile. Nested blocks share the
    outer cache."""
    if _CACHE.get() is not None:
        yield
        return
    token = _CACHE.set({})
    try:
        yield
    finally:
        _CACHE.reset(token)


@dataclass(frozen=True)
class _Failed:
    error: Exception


def cached(key: Hashable, fetch: Callable[[], T]) -> T:
    """``fetch()``, remembered under ``key`` inside :func:`host_lookups` (its error too: it is raised again); outside
    one, every call asks."""
    cache = _CACHE.get()
    if cache is None:
        return fetch()
    if key in cache:
        hit = cache[key]
        if isinstance(hit, _Failed):
            raise hit.error
        return hit
    try:
        value = fetch()
    except Exception as e:
        cache[key] = _Failed(e)
        raise
    cache[key] = value
    return value


@dataclass(frozen=True)
class Check:
    """The outcome of a stale check: ``reason`` if the subject no longer applies, ``error`` if the check could not be
    made (unknown — never stale), neither if the request is current."""

    reason: str = ""
    error: str = ""

    @property
    def stale(self) -> bool:
        return bool(self.reason)

    @property
    def unknown(self) -> bool:
        return bool(self.error)


def check(req: DecisionRequest) -> Check:
    """Ask ``req``'s kind whether its subject still applies. Any error of the check is *unknown*, never stale."""
    try:
        reason = get_kind(req.kind).stale_reason(req)
    except Exception as e:  # noqa: BLE001 — a host or repository error: unknown, the request stays as it is
        return Check(error=_redact(str(e))[:REASON_MAX_CHARS] or type(e).__name__)
    return Check(reason=_redact(reason)[:REASON_MAX_CHARS] if reason else "")


def mark_stale(req: DecisionRequest, reason: str, *, wake: Waker | None = None) -> DecisionRequest | None:
    """Move ``req`` from ``pending`` to ``stale`` (compare-and-set) with ``reason`` and the time, then wake its
    waiting run once (it ends). Returns the stale request, or ``None`` if it was decided meanwhile (an approval that
    came first stays)."""
    try:
        done = _store.decision_store().transition(
            req.id,
            DecisionStatus.STALE,
            expect=[DecisionStatus.PENDING],
            decided_by=STALE_ACTOR,
            decided_at=_store.utc_now(),
            result=reason,
        )
    except DecisionError:
        return None
    log.info(t("decisions.went_stale", id=req.id, kind=req.kind, reason=reason))
    if wake is not None and done.run_id and done.blocks:
        try:
            wake(done)
        except Exception as e:  # noqa: BLE001 — the run stays needs_approval; "Resume" or a restart ends it
            log.warning("decision request %s went stale, waking its run failed: %s", done.id, e)
    return done


def settle(req: DecisionRequest, *, wake: Waker | None = None) -> tuple[DecisionRequest, Check]:
    """Check a pending ``req`` and, if it went stale, store that (:func:`mark_stale`). Returns the request as it is
    now (re-read if another process decided it meanwhile) and the check."""
    if not req.is_open:
        return req, Check()
    found = check(req)
    if not found.stale:
        return req, found
    done = mark_stale(req, found.reason, wake=wake)
    return (done if done is not None else _store.decision_store().require(req.id)), found


def _pending(limit: int) -> list[DecisionRequest]:
    """Pending requests of kinds the reconcile checks, oldest first (at most ``limit``)."""
    from .kinds import kind_names

    kinds = [name for name in kind_names() if get_kind(name).reconcile_stale]
    ds = _store.decision_store()
    out: list[DecisionRequest] = []
    for kind in kinds:
        cursor = None
        while len(out) < limit:
            page = ds.list(
                _store.Query(statuses=[DecisionStatus.PENDING], kind=kind, limit=_store.MAX_PAGE, cursor=cursor)
            )
            out += page.items
            if not (cursor := page.next_cursor):
                break
    return sorted(out, key=lambda r: (r.requested_at, r.id))[:limit]


def reconcile_pending(*, wake: Waker | None = None, limit: int = RECONCILE_MAX_REQUESTS) -> list[str]:
    """The server's periodic stale check (about every two minutes, with the ``human_input`` reconcile): every pending
    request of a kind that can go stale (:attr:`~fabrikant.decisions.kinds.Kind.reconcile_stale`) is checked, host
    lookups cached for the poll; a stale one is stored and its run woken. A check that fails is logged and leaves
    the request pending. Returns the ids that went stale."""
    went: list[str] = []
    with host_lookups():
        for req in _pending(limit):
            found = check(req)
            if found.unknown:
                log.warning(t("decisions.stale_check_unknown", id=req.id, error=found.error))
            elif found.stale and mark_stale(req, found.reason, wake=wake) is not None:
                went.append(req.id)
    return went
