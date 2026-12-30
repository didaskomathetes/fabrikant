"""Retry chains (ADR 0036): store, state machine, policy, trigger keys,
cron validation, chain updates, starting attempts, UI actions.

Isolated via ``ChainStore(path=tmp)``; ``config.STATE_DIR`` is already
isolated per test (conftest).
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import pytest
from helpers import http_error, not_none, put_run

from fabrikant import config, pause, retry_chains, specs
from fabrikant.hosting import Issue, PullRequest
from fabrikant.retry import RetryPolicy
from fabrikant.retry.triggers import trigger_labels_hold, trigger_skips_blocked
from fabrikant.retry_chains import (
    BACKFILL_STAGGER,
    CHAIN_TRANSITIONS,
    BackfillSummary,
    ChainAction,
    ChainState,
    ChainStore,
    RetryBlocked,
    RetryChain,
    RunEnd,
    _attempt_vars,
    _AttemptVars,
    _decide_outcome,
    _load_item,
    _trigger_for_key,
    backfill_chains,
    cron_min_interval,
    dismiss_chain,
    on_run_finished,
    on_run_finished_safe,
    policy_for,
    record_run_end,
    release_stale_claims,
    retry_now,
    start_due_attempts,
    trigger_key,
    validate_retry_cron,
)
from fabrikant.runmodel import FailureKind, InvalidTransition, check_transition

# The run store matters here: the SQL store on SQLite, in CI also on PostgreSQL (see conftest).

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
FINISHED = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
CRON_KEY = "cron:* * * * *"
ISSUE_KEY = "issue:owner/repo#42"
PR_KEY = "pr:owner/repo#7"


@pytest.fixture(autouse=True)
def _clear_cron_cache():
    """Clear the cron interval cache per test (module-global)."""
    retry_chains._cron_interval_cache.clear()
    yield
    retry_chains._cron_interval_cache.clear()


@pytest.fixture
def store(tmp_path):
    return ChainStore(path=tmp_path / "retry-chains.json")


@pytest.fixture
def fake_now(monkeypatch):
    """Pin ``config.utcnow`` to the fixed ``NOW`` (deterministic due checks)."""
    monkeypatch.setattr(config, "utcnow", lambda: NOW)
    return NOW


def _write_chain(store, project="p", loop="l", key=CRON_KEY, state=ChainState.PENDING, **fields):
    """Write a chain with full field control into the store (merge, not replace)."""
    chain = RetryChain(
        project=project,
        loop=loop,
        trigger_key=key,
        state=state,
        next_attempt_at=fields.pop("next_attempt_at", ""),
        last_run_id=fields.pop("last_run_id", ""),
        claimed_run_id=fields.pop("claimed_run_id", ""),
        created=fields.pop("created", NOW.isoformat()),
        updated=fields.pop("updated", NOW.isoformat()),
    )
    chains = store._load()
    chains[chain.key] = asdict(chain)
    store._save(chains)
    return store.get(project, loop, key)


def _spec(github="owner/repo", trigger_type="on_issue", loop_retry=None, project_retry=None):
    """Minimal spec for policy/trigger tests."""
    loop = {"triggers": [{"type": trigger_type, "repo": github}]}
    if loop_retry is not None:
        loop["retry"] = loop_retry
    spec = {"name": "p", "github": github, "loops": {"l": loop}}
    if project_retry is not None:
        spec["retry"] = project_retry
    return spec


# ---------------------------------------------------------------- State machine
def test_chain_transitions_table():
    assert CHAIN_TRANSITIONS[ChainState.PENDING] == frozenset(
        {ChainState.EXHAUSTED, ChainState.RESOLVED, ChainState.DISMISSED}
    )
    assert CHAIN_TRANSITIONS[ChainState.EXHAUSTED] == frozenset(
        {ChainState.PENDING, ChainState.RESOLVED, ChainState.DISMISSED}
    )
    assert CHAIN_TRANSITIONS[ChainState.RESOLVED] == frozenset()
    assert CHAIN_TRANSITIONS[ChainState.DISMISSED] == frozenset()


@pytest.mark.parametrize(
    ("cur", "target"),
    [
        (ChainState.PENDING, ChainState.EXHAUSTED),
        (ChainState.PENDING, ChainState.RESOLVED),
        (ChainState.PENDING, ChainState.DISMISSED),
        (ChainState.EXHAUSTED, ChainState.PENDING),
        (ChainState.EXHAUSTED, ChainState.RESOLVED),
        (ChainState.EXHAUSTED, ChainState.DISMISSED),
    ],
)
def test_check_transition_allowed(cur, target):
    assert check_transition(CHAIN_TRANSITIONS, cur, target) is target


@pytest.mark.parametrize(
    ("cur", "target"),
    [
        (ChainState.PENDING, ChainState.PENDING),
        (ChainState.EXHAUSTED, ChainState.EXHAUSTED),
        (ChainState.RESOLVED, ChainState.PENDING),
        (ChainState.RESOLVED, ChainState.EXHAUSTED),
        (ChainState.RESOLVED, ChainState.DISMISSED),
        (ChainState.DISMISSED, ChainState.PENDING),
        (ChainState.DISMISSED, ChainState.EXHAUSTED),
        (ChainState.DISMISSED, ChainState.RESOLVED),
    ],
)
def test_check_transition_forbidden(cur, target):
    with pytest.raises(InvalidTransition):
        check_transition(CHAIN_TRANSITIONS, cur, target)


# ---------------------------------------------------------------- ChainStore.create
def test_create_pending(store):
    chain = store.create("p", "l", CRON_KEY, next_attempt_at=NOW, last_run_id="r1", now=NOW)
    assert chain.state is ChainState.PENDING
    assert chain.next_attempt_at == NOW.isoformat()
    assert chain.last_run_id == "r1"
    assert chain.claimed_run_id == ""
    assert store.get("p", "l", CRON_KEY) is not None


def test_create_blocked_by_pending(store):
    store.create("p", "l", CRON_KEY, next_attempt_at=NOW, last_run_id="r1", now=NOW)
    with pytest.raises(ValueError, match="bereits pending"):
        store.create("p", "l", CRON_KEY, next_attempt_at=NOW, last_run_id="r2", now=NOW)


@pytest.mark.parametrize("state", [ChainState.EXHAUSTED, ChainState.RESOLVED, ChainState.DISMISSED])
def test_create_allowed_after_terminal(store, state):
    _write_chain(store, state=state)
    chain = store.create("p", "l", CRON_KEY, next_attempt_at=NOW, last_run_id="r2", now=NOW)
    assert chain.state is ChainState.PENDING
    assert chain.last_run_id == "r2"


def test_create_exhausted_for_backfill(store):
    """Backfill: create directly as ``exhausted`` (without a due attempt)."""
    chain = store.create(
        "p", "l", ISSUE_KEY, next_attempt_at=None, last_run_id="r9", now=NOW, state=ChainState.EXHAUSTED
    )
    assert (chain.state, chain.next_attempt_at, chain.last_run_id) == (ChainState.EXHAUSTED, "", "r9")
    assert store.get("p", "l", ISSUE_KEY) is not None


@pytest.mark.parametrize(
    ("state", "next_at"),
    [(ChainState.PENDING, None), (ChainState.EXHAUSTED, NOW)],
)
def test_create_rejects_inconsistent_state(store, state, next_at):
    with pytest.raises(ValueError, match="next_attempt_at"):
        store.create("p", "l", CRON_KEY, next_attempt_at=next_at, last_run_id="r1", now=NOW, state=state)
    assert store.get("p", "l", CRON_KEY) is None


# ---------------------------------------------------------------- ChainStore.claim
def test_claim_success_when_due(store):
    _write_chain(store, next_attempt_at=(NOW - timedelta(minutes=1)).isoformat())
    assert store.claim("p", "l", CRON_KEY, "run1", NOW) is True
    assert store.get("p", "l", CRON_KEY).claimed_run_id == "run1"


def test_claim_fails_when_not_due(store):
    _write_chain(store, next_attempt_at=(NOW + timedelta(minutes=5)).isoformat())
    assert store.claim("p", "l", CRON_KEY, "run1", NOW) is False
    assert store.get("p", "l", CRON_KEY).claimed_run_id == ""


def test_claim_fails_when_claimed(store):
    _write_chain(store, next_attempt_at=NOW.isoformat(), claimed_run_id="other")
    assert store.claim("p", "l", CRON_KEY, "run1", NOW) is False


def test_claim_fails_when_not_pending(store):
    _write_chain(store, state=ChainState.EXHAUSTED, next_attempt_at=NOW.isoformat())
    assert store.claim("p", "l", CRON_KEY, "run1", NOW) is False


def test_claim_fails_when_missing(store):
    assert store.claim("p", "l", CRON_KEY, "run1", NOW) is False


def test_claim_force_from_exhausted(store):
    _write_chain(store, state=ChainState.EXHAUSTED)
    assert store.claim("p", "l", CRON_KEY, "run1", NOW, force=True) is True
    chain = store.get("p", "l", CRON_KEY)
    # Back to pending in the same transaction — the claim stays with the new run.
    assert (chain.state, chain.claimed_run_id, chain.next_attempt_at) == (ChainState.PENDING, "run1", "")


def test_claim_force_rejects_pending(store):
    _write_chain(store, next_attempt_at=NOW.isoformat())
    assert store.claim("p", "l", CRON_KEY, "run1", NOW, force=True) is False


def test_claim_force_rejects_claimed_exhausted(store):
    _write_chain(store, state=ChainState.EXHAUSTED, claimed_run_id="other")
    assert store.claim("p", "l", CRON_KEY, "run1", NOW, force=True) is False


# ---------------------------------------------------------------- ChainStore.transition
def test_transition_sets_next_attempt_at(store):
    _write_chain(store, next_attempt_at="")
    new_at = NOW + timedelta(hours=1)
    updated = store.transition("p", "l", CRON_KEY, to=ChainState.EXHAUSTED, now=NOW, next_attempt_at=new_at)
    assert updated.next_attempt_at == new_at.isoformat()


def test_transition_none_deletes_next_attempt_at(store):
    _write_chain(store, next_attempt_at=NOW.isoformat())
    updated = store.transition("p", "l", CRON_KEY, to=ChainState.EXHAUSTED, now=NOW, next_attempt_at=None)
    assert updated.next_attempt_at == ""


def test_transition_unset_keeps_next_attempt_at(store):
    _write_chain(store, next_attempt_at=NOW.isoformat())
    updated = store.transition("p", "l", CRON_KEY, to=ChainState.EXHAUSTED, now=NOW)
    assert updated.next_attempt_at == NOW.isoformat()


def test_transition_updates_last_run_id(store):
    _write_chain(store, last_run_id="old")
    updated = store.transition("p", "l", CRON_KEY, to=ChainState.EXHAUSTED, now=NOW, last_run_id="new")
    assert updated.last_run_id == "new"


def test_transition_keeps_last_run_id_when_none(store):
    _write_chain(store, last_run_id="old")
    updated = store.transition("p", "l", CRON_KEY, to=ChainState.EXHAUSTED, now=NOW)
    assert updated.last_run_id == "old"


def test_transition_releases_claim(store):
    _write_chain(store, claimed_run_id="run1")
    updated = store.transition("p", "l", CRON_KEY, to=ChainState.EXHAUSTED, now=NOW)
    assert updated.claimed_run_id == ""


def test_transition_missing_returns_none(store):
    assert store.transition("p", "l", CRON_KEY, to=ChainState.EXHAUSTED, now=NOW) is None


def test_transition_forbidden_raises(store):
    _write_chain(store, state=ChainState.RESOLVED)
    with pytest.raises(InvalidTransition):
        store.transition("p", "l", CRON_KEY, to=ChainState.PENDING, now=NOW)


def test_transition_to_none_keeps_state(store):
    _write_chain(store, claimed_run_id="run1", next_attempt_at=NOW.isoformat())
    updated = store.transition("p", "l", CRON_KEY, to=None, now=NOW)
    assert (updated.state, updated.claimed_run_id) == (ChainState.PENDING, "")


def test_transition_expect_claim_mismatch_raises(store):
    _write_chain(store, claimed_run_id="other")
    with pytest.raises(retry_chains.ClaimConflict):
        store.transition("p", "l", CRON_KEY, to=ChainState.EXHAUSTED, now=NOW, expect_claim="")
    assert store.get("p", "l", CRON_KEY).claimed_run_id == "other"


# ---------------------------------------------------------------- ChainStore.release_claim / set_state
def test_release_claim_by_owner(store):
    _write_chain(store, claimed_run_id="run1", last_run_id="r1")
    updated = store.release_claim("p", "l", CRON_KEY, "run1", NOW, to=ChainState.EXHAUSTED, next_attempt_at=None)
    assert updated.state is ChainState.EXHAUSTED
    assert updated.next_attempt_at == ""
    assert updated.last_run_id == "r1"
    assert updated.claimed_run_id == ""


def test_release_claim_of_other_run_is_noop(store):
    """Compare-and-release: a foreign claim stays untouched."""
    _write_chain(store, claimed_run_id="other", next_attempt_at=NOW.isoformat())
    assert store.release_claim("p", "l", CRON_KEY, "run1", NOW) is None
    assert store.get("p", "l", CRON_KEY).claimed_run_id == "other"


def test_release_claim_forbidden_transition_is_noop(store):
    _write_chain(store, state=ChainState.RESOLVED, claimed_run_id="run1")
    assert store.release_claim("p", "l", CRON_KEY, "run1", NOW, to=ChainState.PENDING) is None


def test_set_state_dismissed_clears_next_attempt_at(store):
    _write_chain(store, next_attempt_at=NOW.isoformat())
    updated = store.set_state("p", "l", CRON_KEY, ChainState.DISMISSED, NOW)
    assert updated.state is ChainState.DISMISSED
    assert updated.next_attempt_at == ""


def test_set_state_resolved_keeps_next_attempt_at(store):
    _write_chain(store, next_attempt_at=NOW.isoformat())
    updated = store.set_state("p", "l", CRON_KEY, ChainState.RESOLVED, NOW)
    assert updated.state is ChainState.RESOLVED
    assert updated.next_attempt_at == NOW.isoformat()


# ---------------------------------------------------------------- ChainStore.due
def test_due_returns_pending_due_unclaimed(store):
    _write_chain(store, next_attempt_at=(NOW - timedelta(minutes=1)).isoformat())
    due = store.due(NOW)
    assert len(due) == 1
    assert due[0].state is ChainState.PENDING


def test_due_excludes_not_due(store):
    _write_chain(store, next_attempt_at=(NOW + timedelta(minutes=5)).isoformat())
    assert store.due(NOW) == []


def test_due_excludes_claimed(store):
    _write_chain(store, next_attempt_at=NOW.isoformat(), claimed_run_id="run1")
    assert store.due(NOW) == []


def test_due_excludes_non_pending(store):
    _write_chain(store, state=ChainState.EXHAUSTED, next_attempt_at=NOW.isoformat())
    assert store.due(NOW) == []


# ---------------------------------------------------------------- ChainStore.all / get / robustness
def test_all_returns_all_chains(store):
    _write_chain(store, key=CRON_KEY)
    _write_chain(store, key=ISSUE_KEY)
    assert len(store.all()) == 2


def test_all_skips_corrupt_entries(store, tmp_path):
    _write_chain(store, key=CRON_KEY)
    p = store.root
    data = json.loads(p.read_text())
    data["bad::entry::x"] = "not-a-dict"
    data["bad2::entry::y"] = {"state": "bogus"}
    p.write_text(json.dumps(data))
    assert len(store.all()) == 1


def test_get_missing_returns_none(store):
    assert store.get("p", "l", "nope") is None


def test_load_corrupt_file_raises(store):
    store.root.write_text("{not json")
    with pytest.raises(retry_chains.ChainStoreCorrupt):
        store._load()


def test_corrupt_store_refuses_mutation(store):
    """A truncated store must not delete all chains on the next write."""
    store.root.write_text('{"p::l::cron:x": {"state": "pending"')
    with pytest.raises(retry_chains.ChainStoreCorrupt):
        store.create("p", "l", CRON_KEY, next_attempt_at=NOW, last_run_id="r0", now=NOW)
    assert store.root.read_text() == '{"p::l::cron:x": {"state": "pending"'


def test_load_non_object_raises(store):
    store.root.write_text("[]")
    with pytest.raises(retry_chains.ChainStoreCorrupt):
        store._load()


# ---------------------------------------------------------------- policy_for
def test_policy_for_none_when_no_retry():
    assert policy_for(_spec(), "l") is None


def test_policy_for_project_level():
    spec = _spec(project_retry={"max": 2, "backoff": ["1m"]})
    policy = policy_for(spec, "l")
    assert policy is not None
    assert policy.max == 2
    assert policy.backoff == (timedelta(minutes=1),)


def test_policy_for_loop_overrides_project():
    spec = _spec(
        project_retry={"max": 5, "backoff": ["10m"]},
        loop_retry={"max": 2, "backoff": ["1m"]},
    )
    policy = policy_for(spec, "l")
    assert policy is not None
    assert policy.max == 2
    assert policy.backoff == (timedelta(minutes=1),)


def test_policy_for_loop_max_zero_disables():
    spec = _spec(project_retry={"max": 5}, loop_retry={"max": 0})
    assert policy_for(spec, "l") is None


def test_policy_for_tolerant_parse_of_bad_block():
    # Broken blocks are spec errors (specs.py validates); tolerant here:
    # no raise, but a policy with defaults (errors land in `errs`, which
    # `policy_for` discards).
    spec = _spec(loop_retry={"max": "lots"})
    policy = policy_for(spec, "l")
    assert policy is not None
    assert policy.max == 3  # Default


_TEMPLATE_RETRY_DEFAULT = {
    "max": 3,
    "backoff": ["5m", "30m", "2h"],
    "on": ["interrupted", "transient"],
    "max_wait": "24h",
}


def _with_template_default(spec, default=None):
    spec[config.TEMPLATE_RETRY_DEFAULTS_KEY] = {"l": default or _TEMPLATE_RETRY_DEFAULT}
    spec["template_retry"] = True
    return spec


def test_policy_for_bundled_template_default():
    policy = policy_for(_with_template_default(_spec()), "l")
    assert policy == RetryPolicy(
        max=3,
        backoff=(timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2)),
        on=frozenset({FailureKind.INTERRUPTED, FailureKind.TRANSIENT}),
        max_wait=timedelta(hours=24),
    )


@pytest.mark.parametrize("setting", [{}, {"template_retry": False}])
def test_policy_for_template_default_is_opt_in(setting):
    spec = _with_template_default(_spec())
    del spec["template_retry"]
    assert policy_for({**spec, **setting}, "l") is None


def test_policy_for_loop_block_replaces_template_default_without_field_merge():
    policy = policy_for(_with_template_default(_spec(loop_retry={"max": 1})), "l")
    assert policy == RetryPolicy(max=1)


def test_policy_for_project_block_replaces_template_default():
    spec = _with_template_default(_spec(project_retry={"max": 2, "backoff": ["7m"]}))
    policy = policy_for(spec, "l")
    assert policy is not None
    assert policy.max == 2 and policy.backoff == (timedelta(minutes=7),)


@pytest.mark.parametrize("project_retry", [{"max": 0}, {"max": 5}])
def test_policy_for_loop_max_zero_disables_template_default(project_retry):
    spec = _with_template_default(_spec(project_retry=project_retry, loop_retry={"max": 0}))
    assert policy_for(spec, "l") is None


def test_policy_for_project_max_zero_disables_template_default():
    spec = _with_template_default(_spec(project_retry={"max": 0}))
    assert policy_for(spec, "l") is None


def test_policy_for_cron_suppresses_template_default_but_not_loop_retry():
    spec = _with_template_default(_spec(trigger_type="on_issue"))
    spec["loops"]["l"]["triggers"].append({"type": "cron", "cron": "*/5 * * * *"})
    assert policy_for(spec, "l") is None
    spec["loops"]["l"]["retry"] = {"max": 2}
    policy = policy_for(spec, "l")
    assert policy is not None and policy.max == 2


def test_trigger_condition_helpers_defaults():
    spec = _spec(trigger_type="on_issue")
    spec["loops"]["l"]["triggers"] = []
    assert trigger_labels_hold(spec, "l", "on_issue", []) is True
    assert trigger_skips_blocked(spec, "l") is False


def test_trigger_conditions_any_matching_trigger_of_the_repo():
    spec = _spec(trigger_type="on_issue")
    spec["loops"]["l"]["triggers"] = [
        {"type": "on_issue", "repo": "other/one", "labels": ["x"], "skip_blocked": True},
        {"type": "on_issue", "repo": "owner/repo", "labels": ["ready"], "skip_blocked": True},
        {"type": "on_issue", "repo": "owner/repo", "labels": ["other"], "skip_blocked": False},
    ]
    assert trigger_labels_hold(spec, "l", "on_issue", ["ready"], repo="owner/repo") is True
    assert trigger_labels_hold(spec, "l", "on_issue", ["other"], repo="owner/repo") is True
    assert trigger_labels_hold(spec, "l", "on_issue", [], repo="owner/repo") is False
    assert trigger_labels_hold(spec, "l", "on_issue", ["x"], repo="owner/repo") is False
    assert trigger_skips_blocked(spec, "l", repo="owner/repo", labels=["ready"]) is True
    assert trigger_skips_blocked(spec, "l", repo="owner/repo", labels=["other"]) is False
    assert trigger_skips_blocked(spec, "l", repo="owner/repo", labels=["x"]) is False


# ---------------------------------------------------------------- trigger_key
def test_trigger_key_cron():
    spec = _spec(trigger_type="cron")
    spec["loops"]["l"]["triggers"] = [{"type": "cron", "cron": "*/5 * * * *"}]
    assert trigger_key(spec, "l", "cron") == "cron:*/5 * * * *"


def test_trigger_key_cron_without_expr_is_none():
    spec = _spec(trigger_type="cron")
    spec["loops"]["l"]["triggers"] = [{"type": "cron"}]
    assert trigger_key(spec, "l", "cron") is None


def test_trigger_key_issue():
    assert trigger_key(_spec(), "l", "on_issue:#42") == "issue:owner/repo#42"


def test_trigger_key_pr_excludes_head_sha():
    assert trigger_key(_spec(trigger_type="on_pr"), "l", "on_pr:#7@abc123") == "pr:owner/repo#7"


def test_trigger_key_no_repo_is_none():
    spec = _spec(github="")
    assert trigger_key(spec, "l", "on_issue:#42") is None


def test_trigger_key_manual_is_none():
    assert trigger_key(_spec(), "l", "manual") is None


def test_trigger_key_uses_repo_of_matching_trigger_type():
    """on_issue in repo A, on_pr in repo B: every key carries its trigger's repo."""
    spec = {
        "name": "p",
        "github": "owner/repo",
        "loops": {"l": {"triggers": [{"type": "on_issue", "repo": "org/a"}, {"type": "on_pr", "repo": "org/b"}]}},
    }
    assert trigger_key(spec, "l", "on_issue:#1") == "issue:org/a#1"
    assert trigger_key(spec, "l", "on_pr:#7@sha") == "pr:org/b#7"


def test_key_for_record_prefers_record_field():
    rec = {"trigger": "cron", "trigger_key": "cron:0 * * * *"}
    assert retry_chains.key_for_record(_spec(trigger_type="cron"), "l", rec) == "cron:0 * * * *"


def test_key_for_record_legacy_recomputes():
    assert retry_chains.key_for_record(_spec(), "l", {"trigger": "on_issue:#42"}) == ISSUE_KEY
    assert retry_chains.key_for_record(None, "l", {"trigger": "on_issue:#42"}) == ""


def test_cron_min_interval_zero_step_is_invalid():
    assert cron_min_interval("*/0 * * * *") is None


def test_trigger_key_repo_falls_back_to_github():
    spec = _spec(github="owner/repo")
    spec["loops"]["l"]["triggers"] = [{"type": "on_issue"}]  # no repo field
    assert trigger_key(spec, "l", "on_issue:#9") == "issue:owner/repo#9"


# ---------------------------------------------------------------- _trigger_for_key
def test_trigger_for_key_issue():
    assert _trigger_for_key(ISSUE_KEY) == "on_issue:#42"


def test_trigger_for_key_pr():
    assert _trigger_for_key(PR_KEY) == "on_pr:#7"


def test_trigger_for_key_cron():
    assert _trigger_for_key(CRON_KEY) == "cron"


def test_trigger_for_key_pr_per_update_uses_updated_at():
    """`reconcile: updated`: the attempt carries the observed updated_at key that the scheduler checks."""
    v = {"pr_head_sha": "abc123", "pr_updated_at": "2026-11-13T15:00:00Z"}
    assert _trigger_for_key(PR_KEY, v, per_update=True) == "on_pr:#7@u20261113T150000Z"
    assert _trigger_for_key(PR_KEY, {}, per_update=True) == "on_pr:#7"


def test_trigger_for_key_pr_uses_head_sha():
    """PR attempts carry the current head SHA (ADR 0023) — reconcile compatibility."""
    assert _trigger_for_key(PR_KEY, {"pr_head_sha": "abc123"}) == "on_pr:#7@abc123"


def test_trigger_for_key_pr_without_sha():
    assert _trigger_for_key(PR_KEY) == "on_pr:#7"
    assert _trigger_for_key(PR_KEY, {}) == "on_pr:#7"


# ---------------------------------------------------------------- cron_min_interval
def test_cron_min_interval_every_minute():
    assert cron_min_interval("* * * * *") == timedelta(minutes=1)


def test_cron_min_interval_every_5_minutes():
    assert cron_min_interval("*/5 * * * *") == timedelta(minutes=5)


def test_cron_min_interval_every_hour():
    assert cron_min_interval("0 * * * *") == timedelta(hours=1)


def test_cron_min_interval_invalid_is_none():
    assert cron_min_interval("not a cron") is None


def test_cron_min_interval_uses_shortest_gap_not_first():
    """01:00→23:00 is 22 h, but 23:00→01:00 is only 2 h."""
    assert cron_min_interval("0 1,23 * * *") == timedelta(hours=2)


def test_cron_min_interval_shortest_gap_across_months():
    # 1st and 28th of each month: shortest gap 28 Feb 2028 → 1 Mar 2028 (leap year) = 2 days.
    assert cron_min_interval("0 0 1,28 * *") == timedelta(days=2)


def test_cron_min_interval_weekly():
    assert cron_min_interval("30 6 * * 1") == timedelta(days=7)


def test_cron_min_interval_single_tick_is_none():
    assert cron_min_interval("0 0 29 2 *") is None  # only 29 Feb in the window


def test_cron_min_interval_invalid_field_is_none():
    assert cron_min_interval("x * * * *") is None


def test_cron_min_interval_cached():
    first = cron_min_interval("* * * * *")
    retry_chains._cron_interval_cache.clear()
    # After clearing the cache it is recomputed — same result.
    assert cron_min_interval("* * * * *") == first


# ---------------------------------------------------------------- validate_retry_cron
def _cron_ldef(expr="*/5 * * * *"):
    return {"triggers": [{"type": "cron", "cron": expr}]}


def test_validate_retry_cron_no_policy_no_errors():
    errs, warns = validate_retry_cron(_spec(), "l", _cron_ldef(), None)
    assert errs == [] and warns == []


def test_validate_retry_cron_backoff_ge_interval_is_error():
    policy = RetryPolicy(max=3, backoff=(timedelta(minutes=10),), on=frozenset({FailureKind.TRANSIENT}))
    errs, _ = validate_retry_cron(_spec(), "l", _cron_ldef("*/5 * * * *"), policy)
    assert any("backoff value" in e for e in errs)


def test_validate_retry_cron_backoff_below_interval_no_error():
    policy = RetryPolicy(max=3, backoff=(timedelta(minutes=1),), on=frozenset({FailureKind.TRANSIENT}))
    errs, _ = validate_retry_cron(_spec(), "l", _cron_ldef("*/5 * * * *"), policy)
    assert errs == []


def test_validate_retry_cron_ignores_backoff_beyond_max():
    """max: 1 uses only the first backoff value; 2h (never used) is not an error."""
    policy = RetryPolicy(
        max=1, backoff=(timedelta(minutes=5), timedelta(hours=2)), on=frozenset({FailureKind.TRANSIENT})
    )
    errs, _ = validate_retry_cron(_spec(), "l", _cron_ldef("0 * * * *"), policy)
    assert errs == []


def test_validate_retry_cron_total_exceeds_interval_is_warning():
    policy = RetryPolicy(max=3, backoff=(timedelta(minutes=2),) * 3, on=frozenset({FailureKind.TRANSIENT}))
    _, warns = validate_retry_cron(_spec(), "l", _cron_ldef("*/5 * * * *"), policy)
    assert any("länger als Cron-Intervall" in w for w in warns)


def test_validate_retry_cron_total_within_interval_no_warning():
    policy = RetryPolicy(max=3, backoff=(timedelta(minutes=1),) * 3, on=frozenset({FailureKind.TRANSIENT}))
    _, warns = validate_retry_cron(_spec(), "l", _cron_ldef("*/5 * * * *"), policy)
    assert warns == []


def test_validate_retry_cron_ignores_non_cron_triggers():
    policy = RetryPolicy(max=3, backoff=(timedelta(minutes=10),), on=frozenset({FailureKind.TRANSIENT}))
    errs, warns = validate_retry_cron(_spec(), "l", {"triggers": [{"type": "on_issue"}]}, policy)
    assert errs == [] and warns == []


# ---------------------------------------------------------------- _decide_outcome
def _policy(max=3):
    return RetryPolicy(
        max=max, backoff=(timedelta(minutes=5),), on=frozenset({FailureKind.TRANSIENT, FailureKind.INTERRUPTED})
    )


def _chain(state, next_at="", claimed="", last="r0"):
    return RetryChain(
        project="p",
        loop="l",
        trigger_key=CRON_KEY,
        state=state,
        next_attempt_at=next_at,
        claimed_run_id=claimed,
        last_run_id=last,
    )


def _end(
    status="fail",
    kind=FailureKind.TRANSIENT,
    attempt=0,
    run_id="r1",
    retry_of="",
    retry_after=None,
    retry_blocked=False,
):
    return RunEnd(run_id, status, kind, attempt, retry_of, FINISHED, retry_after, retry_blocked)


def _attempt_run(status="fail", kind=FailureKind.TRANSIENT, attempt=1):
    """Attempt r1, which holds the claim of a pending chain."""
    return _chain(ChainState.PENDING, claimed="r1"), _end(status, kind, attempt, retry_of="r0")


def test_decide_pass_resolves_pending():
    d = _decide_outcome(_chain(ChainState.PENDING), _policy(), _end("pass", attempt=1))
    assert (d.action, d.target) == (ChainAction.TRANSITION, ChainState.RESOLVED)
    assert d.next_attempt_at is retry_chains._UNSET


def test_decide_pass_resolves_even_while_other_attempt_claims():
    """ADR 0036: a pass of the same key (even a manual one) resolves the chain."""
    d = _decide_outcome(_chain(ChainState.PENDING, claimed="other"), _policy(), _end("pass"))
    assert (d.action, d.target) == (ChainAction.TRANSITION, ChainState.RESOLVED)


def test_decide_pass_no_chain_is_none():
    d = _decide_outcome(None, _policy(), _end("pass"))
    assert d.action is ChainAction.NONE and d.in_chain is False


def test_decide_rejected_attempt_dismisses():
    chain, run = _attempt_run("rejected")
    d = _decide_outcome(chain, _policy(), run)
    assert (d.action, d.target) == (ChainAction.TRANSITION, ChainState.DISMISSED)
    assert d.next_attempt_at is None


def test_decide_canceled_attempt_dismisses():
    chain, run = _attempt_run("canceled", kind=FailureKind.UNKNOWN)
    d = _decide_outcome(chain, _policy(), run)
    assert (d.action, d.target) == (ChainAction.TRANSITION, ChainState.DISMISSED)
    assert d.next_attempt_at is None


def test_decide_canceled_foreign_run_is_none():
    d = _decide_outcome(_chain(ChainState.PENDING), _policy(), _end("canceled"))
    assert d.action is ChainAction.NONE and d.in_chain is False


def test_decide_rejected_foreign_run_is_none():
    d = _decide_outcome(_chain(ChainState.PENDING), _policy(), _end("rejected"))
    assert d.action is ChainAction.NONE and d.in_chain is False


def test_decide_rejected_no_chain_is_none():
    d = _decide_outcome(None, _policy(), _end("rejected"))
    assert d.action is ChainAction.NONE


def test_decide_needs_approval_keeps_claim():
    chain, run = _attempt_run("needs_approval")
    d = _decide_outcome(chain, _policy(), run)
    assert d.action is ChainAction.NONE and d.in_chain is True


def test_decide_attempt_fail_below_max_stays_pending():
    chain, run = _attempt_run(attempt=1)
    d = _decide_outcome(chain, _policy(max=3), run)
    assert (d.action, d.target) == (ChainAction.TRANSITION, ChainState.PENDING)
    assert d.next_attempt_at == FINISHED + timedelta(minutes=5)
    assert d.last_run_id == "r1"
    assert d.attempt == 2


def test_decide_attempt_fail_at_max_exhausts():
    chain, run = _attempt_run(attempt=3)
    d = _decide_outcome(chain, _policy(max=3), run)
    assert (d.action, d.target) == (ChainAction.TRANSITION, ChainState.EXHAUSTED)
    assert d.next_attempt_at is None
    assert d.last_run_id == "r1"


def test_decide_attempt_fail_out_of_on_exhausts():
    chain, run = _attempt_run(kind=FailureKind.OUTCOME)
    d = _decide_outcome(chain, _policy(), run)
    assert (d.action, d.target) == (ChainAction.TRANSITION, ChainState.EXHAUSTED)


def test_decide_attempt_fail_blocked_exhausts():
    """A known class with `retry_blocked` (e.g. lost sandbox with identity) ends the chain."""
    chain, _ = _attempt_run()
    run = _end(attempt=1, retry_of="r0", retry_blocked=True)
    d = _decide_outcome(chain, _policy(max=3), run)
    assert (d.action, d.target) == (ChainAction.TRANSITION, ChainState.EXHAUSTED)
    assert d.next_attempt_at is None
    assert d.last_run_id == "r1"


def test_decide_foreign_blocked_fail_does_not_reopen_or_create():
    d = _decide_outcome(_chain(ChainState.EXHAUSTED), _policy(max=3), _end(run_id="tick", retry_blocked=True))
    assert d.action is ChainAction.NONE and d.in_chain is False
    d = _decide_outcome(None, _policy(max=3), _end(run_id="manual", retry_blocked=True))
    assert d.action is ChainAction.NONE and d.in_chain is False


def test_decide_attempt_fail_without_policy_exhausts():
    """Retry switched off while the chain was running: the chain ends, the claim is freed."""
    chain, run = _attempt_run()
    d = _decide_outcome(chain, None, run)
    assert (d.action, d.target) == (ChainAction.TRANSITION, ChainState.EXHAUSTED)


def test_decide_fail_no_policy_no_chain_is_none():
    d = _decide_outcome(None, None, _end())
    assert d.action is ChainAction.NONE and d.in_chain is False


def test_decide_fail_no_chain_creates():
    d = _decide_outcome(None, _policy(max=3), _end())
    assert (d.action, d.target) == (ChainAction.CREATE, ChainState.PENDING)
    assert d.next_attempt_at == FINISHED + timedelta(minutes=5)
    assert d.last_run_id == "r1"
    assert d.attempt == 1


def test_decide_terminal_reopen_creates_fresh_chain():
    for state in (ChainState.RESOLVED, ChainState.DISMISSED):
        d = _decide_outcome(_chain(state), _policy(max=3), _end())
        assert (d.action, d.target) == (ChainAction.CREATE, ChainState.PENDING)


def test_decide_late_attempt_of_dismissed_chain_plans_nothing():
    """Dismissing while an attempt is running: the attempt plans nothing more."""
    d = _decide_outcome(_chain(ChainState.DISMISSED, last="r0"), _policy(), _end(attempt=1, retry_of="r0"))
    assert d.action is ChainAction.NONE
    assert d.in_chain is True  # dismissed state → no alert


def test_decide_foreign_fail_while_attempt_claims_is_none():
    """A third run (manual/webhook) must not release the claim of a running attempt."""
    d = _decide_outcome(_chain(ChainState.PENDING, claimed="attempt"), _policy(), _end(run_id="manual"))
    assert d.action is ChainAction.NONE and d.in_chain is False


def test_decide_foreign_fail_during_backoff_keeps_budget():
    d = _decide_outcome(_chain(ChainState.PENDING, next_at=NOW.isoformat()), _policy(), _end(run_id="manual"))
    assert d.action is ChainAction.NONE and d.in_chain is False


def test_decide_foreign_fail_reopens_exhausted_chain():
    d = _decide_outcome(_chain(ChainState.EXHAUSTED), _policy(), _end(run_id="tick"))
    assert (d.action, d.target, d.attempt) == (ChainAction.TRANSITION, ChainState.PENDING, 1)


def test_decide_foreign_non_retryable_fail_on_exhausted_is_not_in_chain():
    """Otherwise an unrelated failure would be reported as run_exhausted."""
    d = _decide_outcome(_chain(ChainState.EXHAUSTED), _policy(), _end(kind=FailureKind.OUTCOME, run_id="tick"))
    assert d.action is ChainAction.NONE and d.in_chain is False


def test_decide_retry_after_shifts_next_attempt():
    retry_after = FINISHED + timedelta(hours=1)
    d = _decide_outcome(None, _policy(max=3), _end(retry_after=retry_after))
    assert d.next_attempt_at == retry_after  # retry_after > backoff


def test_decide_retry_after_capped_by_max_wait():
    policy = RetryPolicy(
        max=3, backoff=(timedelta(minutes=5),), on=frozenset({FailureKind.TRANSIENT}), max_wait=timedelta(hours=1)
    )
    d = _decide_outcome(None, policy, _end(retry_after=FINISHED + timedelta(hours=5)))
    assert d.next_attempt_at == FINISHED + timedelta(hours=1)  # capped at max_wait


def test_run_end_from_record_clamps_attempt():
    run = RunEnd.from_record({"id": "r", "status": "fail", "attempt": -3}, NOW)
    assert run.attempt == 0 and run.finished == NOW
    assert run.retry_blocked is False
    assert RunEnd.from_record({"id": "r", "status": "fail", "retry_blocked": True}, NOW).retry_blocked is True


# ---------------------------------------------------------------- on_run_finished
def test_on_run_finished_no_key_returns_not_in_chain():
    spec = _spec()
    record = {
        "id": "r1",
        "project": "p",
        "loop": "l",
        "trigger": "manual",
        "status": "fail",
        "failure_kind": "transient",
    }
    assert on_run_finished(spec, "p", "l", record) == {"in_chain": False}


def test_on_run_finished_creates_chain_on_first_failure(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    spec = _spec(loop_retry={"max": 3, "backoff": ["5m"]})
    record = {
        "id": "r1",
        "project": "p",
        "loop": "l",
        "trigger": "on_issue:#42",
        "status": "fail",
        "failure_kind": "transient",
        "attempt": 0,
        "finished": FINISHED.isoformat(),
    }
    info = on_run_finished(spec, "p", "l", record)
    assert info["in_chain"] is True
    assert info["state"] == "pending"
    assert info["attempt"] == 1
    chain = store.get("p", "l", ISSUE_KEY)
    assert chain is not None
    assert chain.state is ChainState.PENDING
    assert chain.last_run_id == "r1"


def test_on_run_finished_uses_record_trigger_key(store, monkeypatch):
    """Spec change during the run (cron expression): the chain is booked
    via the record key, not via the new spec key."""
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    spec = _spec(trigger_type="cron", loop_retry={"max": 3})
    spec["loops"]["l"]["triggers"] = [{"type": "cron", "cron": "*/10 * * * *"}]  # changed
    record = {
        "id": "r1",
        "project": "p",
        "loop": "l",
        "trigger": "cron",
        "trigger_key": "cron:*/5 * * * *",
        "status": "fail",
        "failure_kind": "transient",
        "attempt": 0,
        "finished": FINISHED.isoformat(),
    }
    info = on_run_finished(spec, "p", "l", record)
    assert info["in_chain"] is True
    assert store.get("p", "l", "cron:*/5 * * * *") is not None
    assert store.get("p", "l", "cron:*/10 * * * *") is None


def test_on_run_finished_safe_swallows_store_errors(store, monkeypatch):
    """Full filesystem: the chain bookkeeping must not propagate
    (otherwise the run's alert would be skipped)."""
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)

    def boom(chains):
        raise OSError("no space left on device")

    monkeypatch.setattr(store, "_save", boom)
    spec = _spec(loop_retry={"max": 3})
    assert on_run_finished_safe(spec, "p", "l", _fail_record()) == {"in_chain": False}


def test_on_run_finished_corrupt_store_is_reported(store, monkeypatch, logs):
    """A corrupt chain store is not a conflict: on_run_finished propagates it, _safe reports it."""
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    store.root.write_text("{not json")
    spec = _spec(loop_retry={"max": 3})
    with pytest.raises(retry_chains.ChainStoreCorrupt):
        retry_chains.on_run_finished(spec, "p", "l", _fail_record())
    assert on_run_finished_safe(spec, "p", "l", _fail_record()) == {"in_chain": False}
    assert "nicht gebucht" in logs()


def test_record_run_end_uses_given_projects(store, monkeypatch):
    """Callers with many runs (reaper) pass the once-loaded specs through."""
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: pytest.fail("specs reloaded"))
    info = retry_chains.record_run_end("p", _fail_record(), {"p": _spec(loop_retry={"max": 3})})
    assert info["in_chain"] is True


def test_on_run_finished_exhausts_at_max(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    spec = _spec(loop_retry={"max": 1, "backoff": ["5m"]})
    _write_chain(store, key=ISSUE_KEY, state=ChainState.PENDING, last_run_id="r0", claimed_run_id="r1")
    record = {
        "id": "r1",
        "project": "p",
        "loop": "l",
        "trigger": "on_issue:#42",
        "status": "fail",
        "failure_kind": "transient",
        "attempt": 1,
        "finished": FINISHED.isoformat(),
    }
    info = on_run_finished(spec, "p", "l", record)
    assert info["state"] == "exhausted"
    assert store.get("p", "l", ISSUE_KEY).state is ChainState.EXHAUSTED


def test_on_run_finished_resolves_on_pass(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    spec = _spec(loop_retry={"max": 3})
    _write_chain(store, key=ISSUE_KEY, state=ChainState.PENDING)
    record = {"id": "r1", "project": "p", "loop": "l", "trigger": "on_issue:#42", "status": "pass", "attempt": 1}
    info = on_run_finished(spec, "p", "l", record)
    assert info["state"] == "resolved"
    assert store.get("p", "l", ISSUE_KEY).state is ChainState.RESOLVED


def test_on_run_finished_coerces_bad_attempt_to_zero(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    spec = _spec(loop_retry={"max": 3, "backoff": ["5m"]})
    record = {
        "id": "r1",
        "project": "p",
        "loop": "l",
        "trigger": "on_issue:#42",
        "status": "fail",
        "failure_kind": "transient",
        "attempt": "bogus",
        "finished": FINISHED.isoformat(),
    }
    info = on_run_finished(spec, "p", "l", record)
    assert info["in_chain"] is True
    assert info["attempt"] == 1  # attempt 0 → +1


def test_on_run_finished_conflict_retry_recovers(store, monkeypatch):
    """Parallel state change: the first transition attempt fails,
    the second succeeds (re-decide)."""
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    spec = _spec(loop_retry={"max": 3, "backoff": ["5m"]})
    _write_chain(store, key=ISSUE_KEY, state=ChainState.EXHAUSTED, last_run_id="r0")
    record = {
        "id": "r1",
        "project": "p",
        "loop": "l",
        "trigger": "on_issue:#42",
        "status": "fail",
        "failure_kind": "transient",
        "attempt": 0,
        "finished": FINISHED.isoformat(),
    }
    real_transition = store.transition

    def flaky_transition(*a, **kw):
        flaky_transition.calls = getattr(flaky_transition, "calls", 0) + 1
        if flaky_transition.calls == 1:
            # Simulate: the chain was concurrently set to pending → EXHAUSTED→PENDING
            # would be allowed, but we force a conflict by flipping the state
            # between reading and writing.
            _write_chain(store, key=ISSUE_KEY, state=ChainState.PENDING, last_run_id="r0")
            raise InvalidTransition("simulated conflict")
        return real_transition(*a, **kw)

    monkeypatch.setattr(store, "transition", flaky_transition)
    info = on_run_finished(spec, "p", "l", record)
    # Re-decided from pending: the run holds no claim → foreign run,
    # the chain keeps planning unchanged (budget not reset).
    assert flaky_transition.calls == 1
    assert info == {"in_chain": False}
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.last_run_id) == (ChainState.PENDING, "r0")


# ---------------------------------------------------------------- Tri-State GitHub-Fetch
@pytest.fixture
def gh(monkeypatch):
    """Stub the GitHub API; returns the called URLs."""
    calls = []
    state = {"response": {}, "token": "tok"}

    def api(method, url, tok, payload=None):
        calls.append(url)
        resp = state["response"]
        if isinstance(resp, Exception):
            raise resp
        return resp

    monkeypatch.setattr("fabrikant.gitops._gh_token_safe", lambda role="dev": state["token"])
    monkeypatch.setattr("fabrikant.gitops._gh_api", api)
    state["calls"] = calls
    return state


def _load(repo, kind, num, **kw):
    return _load_item({}, repo, kind, int(num), **kw)


def test_gh_get_issue_found(gh):
    gh["response"] = {"number": 42, "title": "t", "body": "b", "state": "open"}
    data, api_error = _load("owner/repo", "issue", "42")
    assert api_error is False
    assert data.title == "t"
    assert gh["calls"] == ["https://api.github.com/repos/owner/repo/issues/42"]


def test_gh_get_pr_uses_pulls_endpoint(gh):
    gh["response"] = {"number": 7, "state": "open", "head": {"ref": "b", "sha": "s"}}
    data, api_error = _load("org/other", "pr", "7")
    assert data.number == 7 and api_error is False
    assert gh["calls"] == ["https://api.github.com/repos/org/other/pulls/7"]


@pytest.mark.parametrize("kind", ["issue", "pr"])
def test_gh_get_closed_is_gone(gh, kind):
    """Closed issues and merged/closed PRs answer 200 — but count as gone."""
    gh["response"] = {"number": 1, "state": "closed", "merged": kind == "pr"}
    assert _load("owner/repo", kind, "1") == (None, False)


def test_gh_get_closed_pr_accepted_when_loop_fires_on_closed(gh):
    """on_pr with ``states: [closed]``: a closed PR is the trigger, not its end."""
    gh["response"] = {"number": 7, "state": "closed"}
    data, api_error = _load("owner/repo", "pr", "7", accept_closed=True)
    assert (data.number, api_error) == (7, False)


def test_attempt_vars_passes_accept_closed_only_for_prs(monkeypatch):
    seen = []
    monkeypatch.setattr(
        retry_chains, "_load_item", lambda s, r, k, n, accept_closed=False: seen.append(accept_closed) or (None, False)
    )
    _attempt_vars(PR_KEY, accept_closed=True)
    _attempt_vars(ISSUE_KEY, accept_closed=True)
    assert seen == [True, False]


@pytest.mark.parametrize(
    ("states", "expected"), [(None, False), (["open"], False), (["closed"], True), (["open", "closed"], True)]
)
def test_pr_accepts_closed(states, expected):
    spec = _spec(trigger_type="on_pr")
    if states is not None:
        spec["loops"]["l"]["triggers"][0]["states"] = states
    assert retry_chains.pr_accepts_closed(spec, "l") is expected


def test_gh_get_404_is_gone(gh):
    gh["response"] = http_error(404)
    assert _load("owner/repo", "issue", "42") == (None, False)


def test_gh_get_api_error_is_transient(gh):
    gh["response"] = http_error(500)
    assert _load("owner/repo", "issue", "42") == (None, True)


def test_gh_get_network_error_is_transient(gh):
    gh["response"] = OSError("boom")
    assert _load("owner/repo", "pr", "42") == (None, True)


def test_gh_get_no_token_is_transient(gh):
    gh["token"] = ""
    assert _load("owner/repo", "issue", "42") == (None, True)
    assert gh["calls"] == []


def test_gh_get_malformed_response_is_gone(gh):
    gh["response"] = ["not", "a", "dict"]
    assert _load("owner/repo", "issue", "42") == (None, False)


def test_attempt_vars_issue_uses_repo_from_key(monkeypatch):
    """The repo comes from the chain key (trigger repo), not from spec.github."""
    seen = []

    def fake_get(spec, repo, kind, num, accept_closed=False):
        seen.append((repo, kind, num))
        return Issue(42, "t", "b", "open", [], ""), False

    monkeypatch.setattr(retry_chains, "_load_item", fake_get)
    result = _attempt_vars("issue:org/other#42")
    assert result.reason == "" and result.dismissed is False and result.blocked is False
    assert result.vars == {"issue_number": 42, "issue_title": "t", "issue_body": "b", "issue_commit_type": "chore"}
    assert seen == [("org/other", "issue", 42)]


def test_attempt_vars_issue_gone(monkeypatch):
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (None, False))
    result = _attempt_vars(ISSUE_KEY)
    assert (result.vars, result.dismissed) == (None, True)
    assert result.reason == retry_chains._t("retry_chains.trigger_no_longer_exists")


def test_attempt_vars_issue_api_error(monkeypatch):
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (None, True))
    result = _attempt_vars(ISSUE_KEY)
    assert (result.vars, result.dismissed, result.reason) == (
        None,
        False,
        retry_chains._t("retry_chains.github_not_reachable"),
    )


def _pr(*, from_fork: bool = False, author: str = "") -> PullRequest:
    return PullRequest(7, "t", "", "open", [], "u", "b", "s", "main", from_fork=from_fork, author=author)


def test_attempt_vars_pr_found(monkeypatch):
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_pr(), False))
    result = _attempt_vars(PR_KEY)
    assert result.reason == "" and result.dismissed is False
    assert result.vars["pr_number"] == 7
    assert result.vars["pr_head_sha"] == "s"
    assert result.vars["pr_author"] == ""


def test_attempt_vars_pr_carries_author(monkeypatch):
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_pr(author="alice"), False))
    result = _attempt_vars(PR_KEY)
    assert result.reason == ""
    assert result.vars["pr_author"] == "alice"


def test_attempt_vars_fork_pr_is_gone(monkeypatch):
    """A retry must not hand a fork's text to the loop when its trigger skips forks."""
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_pr(from_fork=True), False))
    gone = _attempt_vars(PR_KEY)
    assert (gone.vars, gone.dismissed) == (None, True)
    result = _attempt_vars(PR_KEY, accept_forks=True)
    assert result.vars["pr_number"] == 7 and gone.dismissed


@pytest.mark.parametrize(("forks", "expected"), [(None, False), (False, False), ("true", False), (True, True)])
def test_pr_accepts_forks(forks, expected):
    spec = _spec(trigger_type="on_pr")
    if forks is not None:
        spec["loops"]["l"]["triggers"][0]["forks"] = forks
    assert retry_chains.pr_accepts_forks(spec, "l") is expected
    assert retry_chains.pr_accepts_forks(_spec(trigger_type="cron"), "l") is False


def test_attempt_vars_cron_is_empty():
    assert _attempt_vars(CRON_KEY) == _AttemptVars({})


def _issue_spec(**trigger):
    spec = _spec(trigger_type="on_issue")
    spec["loops"]["l"]["triggers"][0].update(trigger)
    return spec


def _issue_found():
    return Issue(42, "t", "b", "open", [], "")


@pytest.mark.parametrize("kind", ["issue", "pr"])
@pytest.mark.parametrize(
    ("labels", "applies"),
    [(["ready"], True), ([], False), (["ready", "hold"], False), (["other"], False)],
)
def test_attempt_vars_rechecks_trigger_labels(monkeypatch, kind, labels, applies):
    key = ISSUE_KEY if kind == "issue" else PR_KEY
    ttype = "on_issue" if kind == "issue" else "on_pr"
    spec = _spec(trigger_type=ttype)
    spec["loops"]["l"]["triggers"][0].update(labels=["ready"], exclude_labels=["hold"])
    item = (
        Issue(42, "t", "b", "open", labels, "")
        if kind == "issue"
        else PullRequest(7, "t", "", "open", labels, "u", "b", "s", "main", from_fork=False)
    )
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (item, False))
    result = _attempt_vars(key, spec, loop_name="l")
    assert (result.vars is not None) is applies
    assert result.dismissed is (not applies)
    assert result.reason == ("" if applies else retry_chains._t("retry_chains.trigger_labels_changed"))


def test_attempt_vars_labels_checked_before_blockers(monkeypatch):
    spec = _issue_spec(skip_blocked=True, labels=["ready"])
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_issue_found(), False))
    monkeypatch.setattr(
        "fabrikant.scheduler._unresolved_blockers",
        lambda *a: pytest.fail("blockers must not be checked when labels no longer match"),
    )
    result = _attempt_vars(ISSUE_KEY, spec, loop_name="l")
    assert result.vars is None and result.dismissed is True
    assert result.reason == retry_chains._t("retry_chains.trigger_labels_changed")


def test_attempt_vars_blocked_issue_waits_without_consuming_budget(monkeypatch):
    spec = _issue_spec(skip_blocked=True)
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_issue_found(), False))
    monkeypatch.setattr(retry_chains, "get_provider", lambda repo, spec=None: object())
    seen = []
    monkeypatch.setattr("fabrikant.scheduler._unresolved_blockers", lambda *a: seen.append(a) or ["#9"])
    blocked = _attempt_vars(ISSUE_KEY, spec, loop_name="l")
    assert (blocked.vars, blocked.reason, blocked.dismissed, blocked.blocked) == (
        None,
        retry_chains._t("retry_chains.issue_blocked", blockers="#9"),
        False,
        True,
    )
    assert seen
    monkeypatch.setattr("fabrikant.scheduler._unresolved_blockers", lambda *a: [])
    result = _attempt_vars(ISSUE_KEY, spec, loop_name="l")
    assert result.reason == "" and result.vars is not None and result.vars["issue_number"] == 42


def test_attempt_vars_blocker_api_error_waits(monkeypatch, logs):
    spec = _issue_spec(skip_blocked=True)
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_issue_found(), False))
    monkeypatch.setattr(retry_chains, "get_provider", lambda repo, spec=None: object())

    def boom(*a):
        raise RuntimeError("boom")

    monkeypatch.setattr("fabrikant.scheduler._unresolved_blockers", boom)
    result = _attempt_vars(ISSUE_KEY, spec, loop_name="l")
    assert result.vars is None and result.dismissed is False and result.blocked is False
    assert result.reason == retry_chains._t("retry_chains.blockers_unavailable")
    assert "blockers" in logs()


def test_attempt_vars_skips_blocker_check_without_skip_blocked(monkeypatch):
    spec = _issue_spec()
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_issue_found(), False))
    monkeypatch.setattr(
        "fabrikant.scheduler._unresolved_blockers",
        lambda *a: pytest.fail("blockers must not be checked without skip_blocked"),
    )
    result = _attempt_vars(ISSUE_KEY, spec, loop_name="l")
    assert result.reason == "" and result.vars is not None and result.vars["issue_number"] == 42


# ---------------------------------------------------------------- on_run_finished: claim ownership
def _fail_record(run_id="r1", attempt=0, retry_of="", status="fail", kind="transient"):
    return {
        "id": run_id,
        "project": "p",
        "loop": "l",
        "trigger": "on_issue:#42",
        "status": status,
        "failure_kind": kind,
        "attempt": attempt,
        "retry_of": retry_of,
        "finished": FINISHED.isoformat(),
    }


def test_on_run_finished_foreign_run_keeps_attempt_claim(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, key=ISSUE_KEY, claimed_run_id="attempt", last_run_id="r0", next_attempt_at=NOW.isoformat())
    info = on_run_finished(_spec(loop_retry={"max": 3}), "p", "l", _fail_record("manual"))
    assert info == {"in_chain": False}  # classic run_failed
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.claimed_run_id, chain.last_run_id) == ("attempt", "r0")


def test_on_run_finished_releases_claim_when_retry_disabled(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, key=ISSUE_KEY, claimed_run_id="r1", last_run_id="r0")
    info = on_run_finished(_spec(), "p", "l", _fail_record(attempt=1, retry_of="r0"))
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.claimed_run_id) == (ChainState.EXHAUSTED, "")
    assert info["state"] == "exhausted"


def test_on_run_finished_rejected_attempt_dismisses(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, key=ISSUE_KEY, claimed_run_id="r1", last_run_id="r0")
    on_run_finished(_spec(loop_retry={"max": 3}), "p", "l", _fail_record(attempt=1, retry_of="r0", status="rejected"))
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.claimed_run_id) == (ChainState.DISMISSED, "")


def test_on_run_finished_canceled_attempt_dismisses(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, key=ISSUE_KEY, claimed_run_id="r1", last_run_id="r0")
    on_run_finished(_spec(loop_retry={"max": 3}), "p", "l", _fail_record(attempt=1, retry_of="r0", status="canceled"))
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.claimed_run_id) == (ChainState.DISMISSED, "")


def test_on_run_finished_dismissed_mid_attempt_plans_nothing(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, key=ISSUE_KEY, claimed_run_id="r1", last_run_id="r0")
    dismiss_chain("p", "l", ISSUE_KEY)
    info = on_run_finished(_spec(loop_retry={"max": 3}), "p", "l", _fail_record(attempt=1, retry_of="r0"))
    assert info["state"] == "dismissed"
    assert [c.state for c in store.all()] == [ChainState.DISMISSED]


def test_on_run_finished_needs_approval_keeps_claim(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, key=ISSUE_KEY, claimed_run_id="r1", last_run_id="r0")
    on_run_finished(_spec(loop_retry={"max": 3}), "p", "l", _fail_record(status="needs_approval", retry_of="r0"))
    assert store.get("p", "l", ISSUE_KEY).claimed_run_id == "r1"


def test_record_run_end_loads_spec(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _spec(loop_retry={"max": 3})})
    info = record_run_end("p", _fail_record())
    assert info["state"] == "pending"


def test_record_run_end_unknown_project(monkeypatch):
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {})
    assert record_run_end("p", _fail_record()) == {"in_chain": False}


# ---------------------------------------------------------------- UI actions
def test_dismiss_chain_from_pending(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, next_attempt_at=NOW.isoformat())
    updated = dismiss_chain("p", "l", CRON_KEY, actor="user:x")
    assert updated is not None
    assert updated.state is ChainState.DISMISSED
    assert updated.next_attempt_at == ""


def test_dismiss_chain_from_exhausted(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, state=ChainState.EXHAUSTED)
    updated = dismiss_chain("p", "l", CRON_KEY)
    assert updated is not None
    assert updated.state is ChainState.DISMISSED


def test_dismiss_chain_missing_returns_none(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    assert dismiss_chain("p", "l", CRON_KEY) is None


def test_dismiss_chain_terminal_returns_none(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, state=ChainState.RESOLVED)
    assert dismiss_chain("p", "l", CRON_KEY) is None


@pytest.fixture
def manual_env(store, monkeypatch, fake_now, runs_dir):
    """retry_now with an intercepted priority worker: ``spawned`` collects the
    calls, ``run(claim)`` executes the attempt."""
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _spec(loop_retry={"max": 3})})
    spawned = []
    monkeypatch.setattr(
        "fabrikant.engine.spawn_priority_worker",
        lambda project, loop, variables, *, work, **kw: spawned.append((variables, work)),
    )
    runs = []
    monkeypatch.setattr("fabrikant.engine.run_loop", lambda *a, **k: runs.append(k) or {})
    return {"store": store, "spawned": spawned, "runs": runs, "run": lambda: spawned[0][1](_FakeClaim())}


def test_retry_now_from_exhausted_keeps_claim(manual_env):
    store = manual_env["store"]
    _write_chain(store, state=ChainState.EXHAUSTED, last_run_id="r0")
    run_id = retry_now("p", "l", CRON_KEY, actor="x")
    assert run_id is not None
    # Chain is pending again (full budget); the new run holds the claim.
    chain = store.get("p", "l", CRON_KEY)
    assert (chain.state, chain.next_attempt_at, chain.claimed_run_id) == (ChainState.PENDING, "", run_id)
    assert len(manual_env["spawned"]) == 1


def test_retry_now_queues_with_priority_claim_on_trigger(manual_env):
    """No non-blocking claim: the priority worker waits for the slot
    (ADR 0015) — with the issue reference from the key for dedup."""
    _write_chain(manual_env["store"], key=ISSUE_KEY, state=ChainState.EXHAUSTED, last_run_id="r0")
    retry_now("p", "l", ISSUE_KEY)
    assert manual_env["spawned"][0][0] == {"issue_number": 42}


def test_retry_now_runs_attempt_zero(manual_env):
    _write_chain(manual_env["store"], state=ChainState.EXHAUSTED, last_run_id="r0")
    run_id = retry_now("p", "l", CRON_KEY)
    manual_env["run"]()
    run = manual_env["runs"][0]
    assert run["run_id"] == run_id
    assert (run["attempt"], run["retry_of"], run["trigger"], run["chain_key"]) == (0, "r0", "cron", CRON_KEY)


def test_retry_now_passes_actor_to_run(manual_env):
    """The actor lands as a name in ``started_by`` (audit, ADR 0030)."""
    _write_chain(manual_env["store"], state=ChainState.EXHAUSTED, last_run_id="r0")
    retry_now("p", "l", CRON_KEY, actor="alice")
    manual_env["run"]()
    assert manual_env["runs"][0]["actor"] == "alice"


def test_retry_now_cannot_start_shelves_chain_and_records_error(manual_env, monkeypatch):
    """Start fails (e.g. loop deleted): chain back to exhausted, and the
    reported run id points to an error record with the reason."""
    from fabrikant.failures import SetupError
    from fabrikant.runs import get_run

    def boom(*a, **k):
        raise SetupError("Unknown loop: l")

    monkeypatch.setattr("fabrikant.engine.run_loop", boom)
    store = manual_env["store"]
    _write_chain(store, state=ChainState.EXHAUSTED, last_run_id="r0")
    run_id = not_none(retry_now("p", "l", CRON_KEY, actor="alice"))
    manual_env["run"]()
    chain = store.get("p", "l", CRON_KEY)
    assert (chain.state, chain.claimed_run_id, chain.last_run_id) == (ChainState.EXHAUSTED, "", "r0")
    rec = get_run(run_id, "p")
    assert rec["status"] == "error" and "Unknown loop" in rec["error"]
    assert (rec["started_by"], rec["retry_of"], rec["trigger_key"]) == ("alice", "r0", CRON_KEY)


def test_retry_now_trigger_gone_dismisses_and_records_error(manual_env, monkeypatch):
    from fabrikant.runs import get_run

    monkeypatch.setattr(retry_chains, "_attempt_vars", lambda key, *a, **kw: _AttemptVars(None, dismissed=True))
    _write_chain(manual_env["store"], key=ISSUE_KEY, state=ChainState.EXHAUSTED, last_run_id="r0")
    run_id = not_none(retry_now("p", "l", ISSUE_KEY))
    manual_env["run"]()
    assert manual_env["store"].get("p", "l", ISSUE_KEY).state is ChainState.DISMISSED
    assert get_run(run_id, "p")["status"] == "error"


def test_retry_now_labels_changed_reports_reason(manual_env, monkeypatch):
    from fabrikant.runs import get_run

    spec = _issue_spec(labels=["ready"])
    spec["loops"]["l"]["retry"] = {"max": 3}
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": spec})
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_issue_found(), False))
    _write_chain(manual_env["store"], key=ISSUE_KEY, state=ChainState.EXHAUSTED, last_run_id="r0")
    run_id = not_none(retry_now("p", "l", ISSUE_KEY))
    manual_env["run"]()
    assert manual_env["store"].get("p", "l", ISSUE_KEY).state is ChainState.DISMISSED
    rec = get_run(run_id, "p")
    assert rec["status"] == "error"
    assert rec["error"] == retry_chains._t(
        "retry_chains.retry_not_started", reason=retry_chains._t("retry_chains.trigger_labels_changed")
    )


def test_retry_now_blocked_issue_reports_blockers(manual_env, monkeypatch):
    from fabrikant.runs import get_run

    spec = _issue_spec(skip_blocked=True)
    spec["loops"]["l"]["retry"] = {"max": 3}
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": spec})
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_issue_found(), False))
    monkeypatch.setattr(retry_chains, "get_provider", lambda repo, spec=None: object())
    monkeypatch.setattr("fabrikant.scheduler._unresolved_blockers", lambda *a: ["#9"])
    _write_chain(manual_env["store"], key=ISSUE_KEY, state=ChainState.EXHAUSTED, last_run_id="r0")
    run_id = not_none(retry_now("p", "l", ISSUE_KEY))
    manual_env["run"]()
    chain = manual_env["store"].get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.claimed_run_id) == (ChainState.EXHAUSTED, "")
    rec = get_run(run_id, "p")
    assert rec["status"] == "error"
    assert rec["error"] == retry_chains._t(
        "retry_chains.retry_not_started",
        reason=retry_chains._t("retry_chains.issue_blocked", blockers="#9"),
    )


def test_retry_now_worker_start_failure(manual_env, monkeypatch):
    def fail(*a, **k):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr("fabrikant.engine.spawn_priority_worker", fail)
    _write_chain(manual_env["store"], state=ChainState.EXHAUSTED, last_run_id="r0")
    with pytest.raises(RetryBlocked):
        retry_now("p", "l", CRON_KEY)
    assert manual_env["store"].get("p", "l", CRON_KEY).state is ChainState.EXHAUSTED


def test_retry_now_disabled_loop_raises(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(pause, "manual_block_reason", lambda p, loop: "disabled")
    _write_chain(store, state=ChainState.EXHAUSTED)
    with pytest.raises(RetryBlocked):
        retry_now("p", "l", CRON_KEY)
    assert store.get("p", "l", CRON_KEY).state is ChainState.EXHAUSTED


def test_retry_now_rejects_pending(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, state=ChainState.PENDING)
    assert retry_now("p", "l", CRON_KEY) is None


def test_retry_now_missing_returns_none(store, monkeypatch):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    assert retry_now("p", "l", CRON_KEY) is None


# ---------------------------------------------------------------- release_stale_claims
def _write_run(runs_dir, rec):
    put_run("p", {"project": "p", "loop": "l", **rec})


def test_release_stale_claims_frees_inactive(store, monkeypatch, runs_dir, fake_now):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, claimed_run_id="r1", last_run_id="r0", next_attempt_at=NOW.isoformat())
    # Run r1 does not exist → not active → claim is released.
    freed = release_stale_claims()
    assert freed == 1
    chain = store.get("p", "l", CRON_KEY)
    assert (chain.claimed_run_id, chain.state, chain.next_attempt_at) == ("", ChainState.PENDING, NOW.isoformat())


def test_release_stale_claims_forced_claim_goes_exhausted(store, monkeypatch, runs_dir, fake_now):
    """retry now again + restart before the attempt writes a record: the
    chain must not stay pending without a due time (cron loop
    dead) — back to exhausted."""
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, claimed_run_id="r1", last_run_id="r0", next_attempt_at="")
    freed = release_stale_claims()
    assert freed == 1
    chain = store.get("p", "l", CRON_KEY)
    assert (chain.state, chain.claimed_run_id, chain.next_attempt_at) == (ChainState.EXHAUSTED, "", "")


def test_release_stale_claims_records_finished_run(store, monkeypatch, runs_dir, fake_now):
    """Run finished but the chain was never updated (e.g. crash): record the end."""
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _spec(loop_retry={"max": 3})})
    _write_chain(store, key=ISSUE_KEY, claimed_run_id="r1", last_run_id="r0")
    _write_run(runs_dir, {"id": "r1", "status": "rejected", "trigger": "on_issue:#42", "retry_of": "r0"})
    assert release_stale_claims() == 1
    assert store.get("p", "l", ISSUE_KEY).state is ChainState.DISMISSED


def test_release_stale_claims_records_canceled_run(store, monkeypatch, runs_dir, fake_now):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _spec(loop_retry={"max": 3})})
    _write_chain(store, key=ISSUE_KEY, claimed_run_id="r1", last_run_id="r0")
    _write_run(runs_dir, {"id": "r1", "status": "canceled", "trigger": "on_issue:#42", "retry_of": "r0"})
    assert release_stale_claims() == 1
    assert store.get("p", "l", ISSUE_KEY).state is ChainState.DISMISSED


def test_release_stale_claims_keeps_running(store, monkeypatch, runs_dir, fake_now):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, claimed_run_id="r1", last_run_id="r0")
    _write_run(runs_dir, {"id": "r1", "status": "running"})
    freed = release_stale_claims()
    assert freed == 0
    assert store.get("p", "l", CRON_KEY).claimed_run_id == "r1"


def test_release_stale_claims_keeps_queued_dispatcher_attempt(store, monkeypatch, runs_dir, fake_now):
    """A server restart must not release the chain claim of an attempt the dispatcher has queued."""
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, key=ISSUE_KEY, claimed_run_id="r1", last_run_id="r0")
    _write_run(
        runs_dir,
        {
            "id": "r1",
            "status": "queued",
            "trigger": "on_issue:#42",
            "trigger_key": ISSUE_KEY,
            "attempt": 1,
            "retry_of": "r0",
        },
    )
    assert release_stale_claims() == 0
    chain = store.get("p", "l", ISSUE_KEY)
    assert chain.claimed_run_id == "r1"
    assert chain.state is ChainState.PENDING


def test_release_stale_claims_keeps_needs_approval(store, monkeypatch, runs_dir, fake_now):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, claimed_run_id="r1", last_run_id="r0")
    _write_run(runs_dir, {"id": "r1", "status": "needs_approval"})
    assert release_stale_claims() == 0


def test_release_stale_claims_ignores_unclaimed(store, monkeypatch, fake_now):
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    _write_chain(store, claimed_run_id="")
    assert release_stale_claims() == 0


def test_reaper_interrupted_run_opens_chain(store, monkeypatch, runs_dir, fake_now):
    """Restart during run 0: the reaper opens the chain (on: [interrupted])."""
    from fabrikant import runs

    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _spec(loop_retry={"max": 3})})
    monkeypatch.setattr(specs, "load_projects", lambda: {"p": _spec(loop_retry={"max": 3})})  # reaper loads once
    _write_run(runs_dir, {"id": "r1", "status": "running", "trigger": "on_issue:#42"})
    assert runs.reap_orphaned_runs() == ["r1"]
    chain = store.get("p", "l", ISSUE_KEY)
    assert chain.state is ChainState.PENDING and chain.last_run_id == "r1"


def test_reaper_interrupted_attempt_consumes_budget(store, monkeypatch, runs_dir, fake_now):
    """Restart during attempt n: the attempt is consumed, the next one after backoff, last_run_id advances."""
    from fabrikant import runs

    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _spec(loop_retry={"max": 3})})
    monkeypatch.setattr(specs, "load_projects", lambda: {"p": _spec(loop_retry={"max": 3})})  # reaper loads once
    _write_chain(store, key=ISSUE_KEY, claimed_run_id="r2", last_run_id="r1", next_attempt_at=NOW.isoformat())
    _write_run(runs_dir, {"id": "r2", "status": "running", "trigger": "on_issue:#42", "attempt": 1, "retry_of": "r1"})
    runs.reap_orphaned_runs()
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.claimed_run_id, chain.last_run_id) == (ChainState.PENDING, "", "r2")
    assert chain.next_attempt_at > NOW.isoformat()


def test_reaper_loads_specs_once(store, monkeypatch, runs_dir, fake_now):
    """Several orphaned runs: the specs are loaded once, not per run."""
    from fabrikant import runs

    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _spec(loop_retry={"max": 3})})
    loads = []
    monkeypatch.setattr(specs, "load_projects", lambda: loads.append(1) or {"p": _spec(loop_retry={"max": 3})})
    for i in range(3):
        _write_run(runs_dir, {"id": f"r{i}", "status": "running", "trigger": f"on_issue:#{40 + i}"})
    assert sorted(runs.reap_orphaned_runs()) == ["r0", "r1", "r2"]
    assert loads == [1]


# ---------------------------------------------------------------- start_due_attempts
@pytest.fixture
def due_env(store, monkeypatch, fake_now):
    """Store, pool and project spec for start_due_attempts."""
    monkeypatch.setattr(retry_chains, "ChainStore", lambda: store)
    submitted = []
    monkeypatch.setattr("fabrikant.engine._get_run_pool", lambda: _FakePool(submitted))
    monkeypatch.setattr(retry_chains, "get_run", lambda rid, proj: None)
    projects = {"p": _spec(loop_retry={"max": 3})}
    monkeypatch.setattr(retry_chains, "load_projects", lambda: projects)
    return {"store": store, "submitted": submitted, "projects": projects}


_PAST = (NOW - timedelta(minutes=1)).isoformat()


def test_start_due_attempts_starts_cron_attempt(due_env):
    store = due_env["store"]
    _write_chain(store, next_attempt_at=_PAST)
    started = start_due_attempts()
    assert len(started) == 1
    assert len(due_env["submitted"]) == 1
    assert store.get("p", "l", CRON_KEY).claimed_run_id == started[0]


def test_start_due_attempts_skips_paused_loop(due_env, monkeypatch):
    store = due_env["store"]
    monkeypatch.setattr(pause, "trigger_blocked", lambda p, loop: True)
    _write_chain(store, next_attempt_at=_PAST)
    assert start_due_attempts() == []
    assert due_env["submitted"] == []
    assert store.get("p", "l", CRON_KEY).claimed_run_id == ""


def test_attempt_dismisses_gone_trigger(due_env, monkeypatch):
    store = due_env["store"]
    monkeypatch.setattr(retry_chains, "_attempt_vars", lambda key, *a, **kw: _AttemptVars(None, dismissed=True))
    _write_chain(store, key=ISSUE_KEY, next_attempt_at=_PAST)
    start_due_attempts()
    due_env["submitted"][0]()
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.claimed_run_id) == (ChainState.DISMISSED, "")


def test_start_due_attempts_makes_no_github_calls(due_env, monkeypatch):
    """The scheduler tick (2 s) does not block on GitHub — the fetch runs in the worker."""
    fetches = []
    monkeypatch.setattr(retry_chains, "_attempt_vars", lambda key, *a, **kw: fetches.append(key) or _AttemptVars({}))
    _write_chain(due_env["store"], key=ISSUE_KEY, next_attempt_at=_PAST)
    assert len(start_due_attempts()) == 1
    assert fetches == []


def test_start_due_attempts_uses_given_projects(due_env, monkeypatch):
    def no_load():
        raise AssertionError("load_projects must not run again")

    monkeypatch.setattr(retry_chains, "load_projects", no_load)
    _write_chain(due_env["store"], next_attempt_at=_PAST)
    assert len(start_due_attempts(due_env["projects"])) == 1


def test_start_due_attempts_passes_accept_closed(due_env):
    spec = _spec(trigger_type="on_pr", loop_retry={"max": 3})
    spec["loops"]["l"]["triggers"][0]["states"] = ["closed"]
    due_env["projects"]["p"] = spec
    _write_chain(due_env["store"], key=PR_KEY, next_attempt_at=_PAST)
    start_due_attempts()
    assert due_env["submitted"][0].__self__.accept_closed is True


def test_attempt_keeps_pending_on_api_error(due_env, monkeypatch):
    """Transient API error: the chain stays pending but is deferred by ATTEMPT_START_DEFER
    — no claim storm (GitHub GET) every 2 s."""
    store = due_env["store"]
    monkeypatch.setattr(retry_chains, "_attempt_vars", lambda key, *a, **kw: _AttemptVars(None, "unreachable"))
    _write_chain(store, key=ISSUE_KEY, next_attempt_at=_PAST)
    start_due_attempts()
    due_env["submitted"][0]()
    chain = store.get("p", "l", ISSUE_KEY)
    assert chain.state is ChainState.PENDING
    assert chain.next_attempt_at == (NOW + retry_chains.ATTEMPT_START_DEFER).isoformat()
    assert start_due_attempts() == []  # next tick: not due


def test_attempt_passes_loop_name_and_dismisses_changed_labels(due_env, monkeypatch):
    spec = _issue_spec(labels=["ready"])
    spec["loops"]["l"]["retry"] = {"max": 3}
    due_env["projects"]["p"] = spec
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_issue_found(), False))
    store = due_env["store"]
    _write_chain(store, key=ISSUE_KEY, next_attempt_at=_PAST)
    start_due_attempts()
    due_env["submitted"][0]()
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.claimed_run_id) == (ChainState.DISMISSED, "")


def test_attempt_waits_pending_when_issue_blocked(due_env, monkeypatch):
    spec = _issue_spec(skip_blocked=True)
    spec["loops"]["l"]["retry"] = {"max": 3}
    due_env["projects"]["p"] = spec
    monkeypatch.setattr(retry_chains, "_load_item", lambda s, r, k, n, **kw: (_issue_found(), False))
    monkeypatch.setattr(retry_chains, "get_provider", lambda repo, spec=None: object())
    monkeypatch.setattr("fabrikant.scheduler._unresolved_blockers", lambda *a: ["#9"])
    store = due_env["store"]
    _write_chain(store, key=ISSUE_KEY, next_attempt_at=_PAST)
    start_due_attempts()
    due_env["submitted"][0]()
    chain = store.get("p", "l", ISSUE_KEY)
    assert chain.state is ChainState.PENDING and chain.claimed_run_id == ""
    assert chain.next_attempt_at == (NOW + retry_chains.BLOCKED_START_DEFER).isoformat()


def test_start_due_attempts_exhausts_when_retry_disabled(due_env):
    store = due_env["store"]
    due_env["projects"]["p"] = _spec()  # retry block removed
    _write_chain(store, next_attempt_at=_PAST)
    assert start_due_attempts() == []
    chain = store.get("p", "l", CRON_KEY)
    assert (chain.state, chain.next_attempt_at) == (ChainState.EXHAUSTED, "")


def test_start_due_attempts_dismisses_when_loop_gone(due_env):
    store = due_env["store"]
    spec = _spec(loop_retry={"max": 3})
    spec["loops"] = {"other": spec["loops"]["l"]}  # loop "l" removed
    due_env["projects"]["p"] = spec
    _write_chain(store, next_attempt_at=_PAST)
    assert start_due_attempts() == []
    assert store.get("p", "l", CRON_KEY).state is ChainState.DISMISSED


def test_start_due_attempts_keeps_pending_when_project_missing(due_env):
    """Missing project (spec currently broken, say): the chain stays pending,
    no dismiss — the next tick tries again."""
    store = due_env["store"]
    due_env["projects"].clear()
    _write_chain(store, next_attempt_at=_PAST)
    assert start_due_attempts() == []
    assert store.get("p", "l", CRON_KEY).state is ChainState.PENDING


def test_start_due_attempts_keeps_pending_when_spec_broken(due_env):
    store = due_env["store"]
    due_env["projects"]["p"] = {"name": "p", "_error": "broken"}
    _write_chain(store, next_attempt_at=_PAST)
    assert start_due_attempts() == []
    assert store.get("p", "l", CRON_KEY).state is ChainState.PENDING


def test_start_due_attempts_derives_attempt_from_last_run(due_env, monkeypatch):
    store = due_env["store"]
    runs = []
    monkeypatch.setattr(retry_chains, "get_run", lambda rid, proj: {"attempt": 2})
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: _FakeClaim())
    monkeypatch.setattr("fabrikant.engine.run_loop", lambda *a, **k: runs.append(k) or {})
    _write_chain(store, next_attempt_at=_PAST, last_run_id="r2")
    started = start_due_attempts()
    due_env["submitted"][0]()
    assert runs[0]["run_id"] == started[0]
    assert (runs[0]["attempt"], runs[0]["retry_of"]) == (3, "r2")


def test_start_due_attempts_fetches_github_once(due_env, monkeypatch):
    store = due_env["store"]
    fetches, runs = [], []
    monkeypatch.setattr(
        retry_chains, "_attempt_vars", lambda key, *a, **kw: fetches.append(key) or _AttemptVars({"issue_number": 42})
    )
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: _FakeClaim())
    monkeypatch.setattr("fabrikant.engine.run_loop", lambda *a, **k: runs.append(k) or {})
    _write_chain(store, key=ISSUE_KEY, next_attempt_at=_PAST)
    start_due_attempts()
    due_env["submitted"][0]()
    assert fetches == [ISSUE_KEY]
    assert runs[0]["initial_vars"] == {"issue_number": 42}
    assert runs[0]["trigger"] == "on_issue:#42"


def test_start_due_attempts_pr_trigger_has_head_sha(due_env, monkeypatch):
    """PR retry on the new head: the trigger carries the SHA (ADR 0023) — otherwise
    reconcile would spawn a second run."""
    store = due_env["store"]
    runs = []
    monkeypatch.setattr(
        retry_chains, "_attempt_vars", lambda key, *a, **kw: _AttemptVars({"pr_number": 7, "pr_head_sha": "abc123"})
    )
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: _FakeClaim())
    monkeypatch.setattr("fabrikant.engine.run_loop", lambda *a, **k: runs.append(k) or {})
    _write_chain(store, key=PR_KEY, next_attempt_at=_PAST)
    start_due_attempts()
    due_env["submitted"][0]()
    assert runs[0]["trigger"] == "on_pr:#7@abc123"


@pytest.mark.parametrize(
    ("last_trigger", "expected"),
    [
        ("on_pr:#7@u20261113T142820Z", "on_pr:#7@u20261113T150000Z"),
        ("on_pr:#7@aaa111", "on_pr:#7@abc123"),
        (None, "on_pr:#7@abc123"),
    ],
)
def test_start_due_attempts_pr_trigger_keeps_run_key_form(due_env, monkeypatch, last_trigger, expected):
    """A retry of a `reconcile: updated` run carries the current updated_at key (which the scheduler
    checks via loop_run_triggers), not the head SHA — otherwise the next poll fires twice."""
    store = due_env["store"]
    runs = []
    v = {"pr_number": 7, "pr_head_sha": "abc123", "pr_updated_at": "2026-11-13T15:00:00Z"}
    monkeypatch.setattr(retry_chains, "_attempt_vars", lambda key, *a, **kw: _AttemptVars(dict(v)))
    last = None if last_trigger is None else {"id": "r1", "trigger": last_trigger}
    monkeypatch.setattr(retry_chains, "get_run", lambda rid, proj: last if rid == "r1" else None)
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: _FakeClaim())
    monkeypatch.setattr("fabrikant.engine.run_loop", lambda *a, **k: runs.append(k) or {})
    _write_chain(store, key=PR_KEY, next_attempt_at=_PAST, last_run_id="r1")
    start_due_attempts()
    due_env["submitted"][0]()
    assert runs[0]["trigger"] == expected


def test_attempt_without_slot_is_deferred(due_env, monkeypatch):
    """No slot: claim freed but next_attempt_at deferred — no claim storm every 2 s."""
    store = due_env["store"]
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: None)
    _write_chain(store, next_attempt_at=_PAST)
    start_due_attempts()
    due_env["submitted"][0]()
    chain = store.get("p", "l", CRON_KEY)
    assert chain.claimed_run_id == ""
    assert chain.next_attempt_at == (NOW + retry_chains.ATTEMPT_START_DEFER).isoformat()
    assert start_due_attempts() == []  # next tick: not due


def test_attempt_paused_after_queueing_is_deferred(due_env, monkeypatch):
    store = due_env["store"]
    claims = []
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: claims.append(1))
    _write_chain(store, next_attempt_at=_PAST)
    start_due_attempts()
    monkeypatch.setattr(pause, "effective_state", lambda p, loop: "paused")
    due_env["submitted"][0]()
    assert claims == []
    chain = store.get("p", "l", CRON_KEY)
    assert chain.claimed_run_id == "" and chain.state is ChainState.PENDING


def test_attempt_run_loop_error_releases_claim(due_env, monkeypatch):
    store = due_env["store"]
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: _FakeClaim())

    def boom(*a, **k):
        raise RuntimeError("setup")

    monkeypatch.setattr("fabrikant.engine.run_loop", boom)
    _write_chain(store, next_attempt_at=_PAST)
    start_due_attempts()
    due_env["submitted"][0]()
    assert store.get("p", "l", CRON_KEY).claimed_run_id == ""


def test_attempt_crash_after_record_consumes_budget(due_env, monkeypatch, runs_dir):
    """run_loop fails after creating the record (e.g. _persist):
    record becomes error, the attempt counts — otherwise a permanent
    crash would loop every minute endlessly."""
    from fabrikant.runs import get_run

    store = due_env["store"]
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: _FakeClaim())
    monkeypatch.setattr(retry_chains, "get_run", get_run)

    def crash(project, loop, *, run_id, **k):
        _write_run(runs_dir, {"id": run_id, "status": "running", "trigger": "cron", "trigger_key": CRON_KEY})
        raise OSError("disk full")

    monkeypatch.setattr("fabrikant.engine.run_loop", crash)
    _write_chain(store, next_attempt_at=_PAST, last_run_id="r0")
    run_id = start_due_attempts()[0]
    due_env["submitted"][0]()
    rec = get_run(run_id, "p")
    assert (rec["status"], rec["error"]) == ("error", "disk full")
    chain = store.get("p", "l", CRON_KEY)
    assert (chain.claimed_run_id, chain.last_run_id) == ("", run_id)  # attempt booked


def test_attempt_record_carries_chain_key(due_env, monkeypatch):
    """The attempt reports to the chain whose claim it holds — even if
    the cron expression has changed since."""
    store = due_env["store"]
    runs = []
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: _FakeClaim())
    monkeypatch.setattr("fabrikant.engine.run_loop", lambda *a, **k: runs.append(k) or {})
    _write_chain(store, key="cron:0 * * * *", next_attempt_at=_PAST)
    start_due_attempts()
    due_env["submitted"][0]()
    assert runs[0]["chain_key"] == "cron:0 * * * *"


def test_attempt_stops_when_claim_cleared(due_env, monkeypatch):
    """Dismissing between claim and start: the attempt must not start
    (the chain is already finished)."""
    store = due_env["store"]
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: _FakeClaim())
    runs = []
    monkeypatch.setattr("fabrikant.engine.run_loop", lambda *a, **k: runs.append(k) or {})
    _write_chain(store, next_attempt_at=_PAST)
    start_due_attempts()
    store.set_state("p", "l", CRON_KEY, ChainState.DISMISSED, NOW)
    due_env["submitted"][0]()
    assert runs == []
    assert store.get("p", "l", CRON_KEY).state is ChainState.DISMISSED


def test_start_due_attempts_skips_not_due(due_env):
    _write_chain(due_env["store"], next_attempt_at=(NOW + timedelta(minutes=5)).isoformat())
    assert start_due_attempts() == []
    assert due_env["submitted"] == []


def test_due_attempts_survive_restart(due_env, runs_dir):
    """Restart (analogous to `requeue_queued_runs`): chains that became due before the restart
    are started by the first tick — overdue ones immediately, the attempt number derived
    from the last run (ADR 0036, decision 5)."""
    from fabrikant import runs

    store = due_env["store"]
    _write_run(
        runs_dir,
        {
            "id": "r1",
            "status": "fail",
            "trigger": "on_issue:#42",
            "attempt": 0,
            "failure_kind": "interrupted",
            "finished": _PAST,
        },
    )
    _write_chain(store, key=ISSUE_KEY, next_attempt_at=_PAST, last_run_id="r1")
    # Restart: reap orphaned runs (none), release stale claims (none),
    # first scheduler tick starts due attempts.
    assert runs.reap_orphaned_runs() == []
    started = start_due_attempts(due_env["projects"])
    assert len(started) == 1
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.claimed_run_id, chain.last_run_id) == (ChainState.PENDING, started[0], "r1")


# ---------------------------------------------------------------- Backfill
def _mk_backfill(runs_dir, store, spec=None):
    """Write runs + call `backfill_chains` against the fixed time `NOW`."""
    spec = spec or _spec(loop_retry={"max": 3})

    def run(run_id, num, kind=None, status="fail", started="2026-01-01T00:00:00+00:00", finished=None, **extra):
        rec = {"id": run_id, "trigger": f"on_issue:#{num}", "status": status, "started": started, **extra}
        if kind:
            rec["failure_kind"] = kind
        if finished:
            rec["finished"] = finished
        _write_run(runs_dir, rec)

    def backfill():
        return backfill_chains(projects={"p": spec}, store=store, now=NOW)

    return run, backfill


@pytest.mark.parametrize("kind", ["interrupted", "transient"])
def test_backfill_retryable_last_run_is_pending(runs_dir, store, kind):
    run, backfill = _mk_backfill(runs_dir, store)
    run("r1", 42, kind=kind, finished="2026-01-01T00:10:00+00:00")
    assert backfill() == BackfillSummary(pending=1)
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.last_run_id) == (ChainState.PENDING, "r1")
    # Run finished long ago → 5m backoff elapsed → staggered one tick after now.
    assert chain.next_attempt_at == (NOW + BACKFILL_STAGGER).isoformat()


def test_backfill_staggers_pending_chains_per_loop(runs_dir, store):
    """The n-th pending chain of a loop is due at least n * 60 s after now."""
    run, backfill = _mk_backfill(runs_dir, store)
    run("r1", 42, kind="transient", finished="2026-01-01T00:10:00+00:00")
    run("r2", 43, kind="transient", finished="2026-01-01T00:10:00+00:00")
    run("r3", 44, kind="transient", finished="2026-01-01T00:10:00+00:00")
    assert backfill() == BackfillSummary(pending=3)
    dues = sorted(store.get("p", "l", f"issue:owner/repo#{n}").next_attempt_at for n in (42, 43, 44))
    assert dues == [(NOW + BACKFILL_STAGGER * i).isoformat() for i in (1, 2, 3)]


def test_backfill_staggers_pending_chains_with_shared_future_retry_after(runs_dir, store):
    """Chains sharing a future `retry_after` are still spaced apart, not due together."""
    run, backfill = _mk_backfill(runs_dir, store)
    retry_after = NOW + timedelta(hours=1)
    finished = (NOW - timedelta(hours=1)).isoformat()
    for i, num in enumerate((42, 43, 44), start=1):
        run(
            f"r{i}",
            num,
            kind="transient",
            finished=finished,
            retry_after=retry_after.isoformat(),
        )
    assert backfill() == BackfillSummary(pending=3)
    dues = sorted(
        datetime.fromisoformat(store.get("p", "l", f"issue:owner/repo#{n}").next_attempt_at) for n in (42, 43, 44)
    )
    assert all(due >= retry_after for due in dues)
    assert all(b - a >= BACKFILL_STAGGER for a, b in zip(dues, dues[1:], strict=False))


def test_backfill_stagger_ignores_far_future_chain_for_others(runs_dir, store):
    """Sorting by lower bound keeps a far-future chain from delaying the rest."""
    run, backfill = _mk_backfill(runs_dir, store)
    finished = (NOW - timedelta(hours=1)).isoformat()
    run("r1", 42, kind="transient", finished=finished, retry_after=(NOW + timedelta(hours=6)).isoformat())
    run("r2", 43, kind="transient", finished=finished)
    run("r3", 44, kind="transient", finished=finished)
    assert backfill() == BackfillSummary(pending=3)
    assert store.get("p", "l", "issue:owner/repo#43").next_attempt_at == (NOW + BACKFILL_STAGGER).isoformat()
    assert store.get("p", "l", "issue:owner/repo#44").next_attempt_at == (NOW + BACKFILL_STAGGER * 2).isoformat()
    assert store.get("p", "l", "issue:owner/repo#42").next_attempt_at == (NOW + timedelta(hours=6)).isoformat()


def test_backfill_stagger_ignores_exhausted_and_resets_per_loop(runs_dir, store):
    """Exhausted chains do not consume a stagger slot; every loop starts at one."""
    spec = _spec(loop_retry={"max": 3})
    spec["loops"]["l2"] = {
        "triggers": [{"type": "on_issue", "repo": "owner/repo"}],
        "retry": {"max": 3},
    }
    run, backfill = _mk_backfill(runs_dir, store, spec=spec)
    run("r1", 42, kind="transient", finished="2026-01-01T00:10:00+00:00")
    run("r2", 43, kind="environment", finished="2026-01-01T00:10:00+00:00")
    run("r3", 44, kind="transient", finished="2026-01-01T00:10:00+00:00")
    run("r4", 45, kind="transient", loop="l2", finished="2026-01-01T00:10:00+00:00")
    assert backfill() == BackfillSummary(pending=3, exhausted=1)
    l1 = sorted(store.get("p", "l", f"issue:owner/repo#{n}").next_attempt_at for n in (42, 44))
    assert l1 == [(NOW + BACKFILL_STAGGER * i).isoformat() for i in (1, 2)]
    assert store.get("p", "l", "issue:owner/repo#43").state is ChainState.EXHAUSTED
    assert store.get("p", "l2", "issue:owner/repo#45").next_attempt_at == (NOW + BACKFILL_STAGGER).isoformat()


def test_backfill_respects_backoff_for_recent_run(runs_dir, store):
    run, backfill = _mk_backfill(runs_dir, store)
    run(
        "r1",
        42,
        kind="transient",
        started=(NOW - timedelta(minutes=6)).isoformat(),
        finished=(NOW - timedelta(minutes=1)).isoformat(),
    )
    backfill()
    chain = store.get("p", "l", ISSUE_KEY)
    assert chain.next_attempt_at == (NOW + timedelta(minutes=4)).isoformat()


@pytest.mark.parametrize(
    ("on", "kind", "state"),
    [
        (["interrupted"], "interrupted", ChainState.PENDING),
        (["interrupted"], "transient", ChainState.EXHAUSTED),
        (["transient"], "transient", ChainState.PENDING),
        (["transient"], "interrupted", ChainState.EXHAUSTED),
    ],
)
def test_backfill_checks_kind_against_policy_on(runs_dir, store, on, kind, state):
    """The last run's class is checked against the loop policy's `on`,
    not against the global retry classes — an `on` subset is not widened
    in the backfill."""
    run, backfill = _mk_backfill(runs_dir, store, spec=_spec(loop_retry={"max": 3, "on": on}))
    run("r1", 42, kind=kind, finished="2026-01-01T00:10:00+00:00")
    summary = backfill()
    assert (summary.pending, summary.exhausted, summary.skipped) == (
        (1, 0, 0) if state is ChainState.PENDING else (0, 1, 0)
    )
    assert store.get("p", "l", ISSUE_KEY).state is state


def test_backfill_caps_retry_after_at_max_wait(runs_dir, store):
    """A reported `retry_after` of the last run determines the due time,
    capped at `max_wait` (same semantics as in a live retry)."""
    run, backfill = _mk_backfill(runs_dir, store, spec=_spec(loop_retry={"max": 3, "max_wait": "2h"}))
    finished = NOW - timedelta(hours=1)
    run("r1", 42, kind="transient", finished=finished.isoformat(), retry_after=(NOW + timedelta(hours=5)).isoformat())
    backfill()
    chain = store.get("p", "l", ISSUE_KEY)
    # retry_after = finished + 5h, max_wait = 2h → due at finished + 2h.
    assert chain.next_attempt_at == (NOW + timedelta(hours=1)).isoformat()


@pytest.mark.parametrize("kind", ["environment", "outcome", "unknown"])
def test_backfill_non_retryable_last_run_is_exhausted(runs_dir, store, kind):
    run, backfill = _mk_backfill(runs_dir, store)
    run("r1", 42, kind=kind)
    assert backfill() == BackfillSummary(exhausted=1)
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.next_attempt_at, chain.last_run_id) == (ChainState.EXHAUSTED, "", "r1")


def test_backfill_run_without_kind_is_exhausted(runs_dir, store):
    """Legacy data without `failure_kind` → never retried automatically, filed away."""
    run, backfill = _mk_backfill(runs_dir, store)
    run("r1", 42)
    backfill()
    assert store.get("p", "l", ISSUE_KEY).state is ChainState.EXHAUSTED


def test_backfill_retry_blocked_last_run_is_exhausted(runs_dir, store):
    run, backfill = _mk_backfill(runs_dir, store)
    run("r1", 42, kind="transient", finished="2026-01-01T00:10:00+00:00", retry_blocked=True)
    assert backfill() == BackfillSummary(exhausted=1)
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.next_attempt_at, chain.last_run_id) == (ChainState.EXHAUSTED, "", "r1")


def test_backfill_uses_kind_of_last_run(runs_dir, store):
    """The last (newest) run's class determines the chain state."""
    run, backfill = _mk_backfill(runs_dir, store)
    run("r1", 42, kind="interrupted", started="2026-01-01T00:00:00+00:00")
    run("r2", 42, kind="environment", started="2026-01-01T01:00:00+00:00")
    assert backfill() == BackfillSummary(exhausted=1)
    assert store.get("p", "l", ISSUE_KEY).last_run_id == "r2"


@pytest.mark.parametrize("status", ["pass", "rejected", "canceled", "queued"])
def test_backfill_skips_group_with_non_failed_run(runs_dir, store, status):
    run, backfill = _mk_backfill(runs_dir, store)
    run("r1", 42, kind="transient", started="2026-01-01T00:00:00+00:00")
    run("r2", 42, status=status, started="2026-01-01T01:00:00+00:00")
    assert backfill() == BackfillSummary(skipped=1)
    assert store.get("p", "l", ISSUE_KEY) is None


def test_backfill_skips_existing_chain(runs_dir, store):
    run, backfill = _mk_backfill(runs_dir, store)
    _write_chain(store, key=ISSUE_KEY, state=ChainState.EXHAUSTED, last_run_id="x")
    run("r1", 42, kind="transient")
    assert backfill() == BackfillSummary(skipped=1)


def test_backfill_is_idempotent(runs_dir, store):
    run, backfill = _mk_backfill(runs_dir, store)
    run("r1", 42, kind="transient")
    run("r2", 7, kind="outcome")
    assert backfill() == BackfillSummary(pending=1, exhausted=1)
    assert backfill() == BackfillSummary(skipped=2)


def test_backfill_skips_loop_without_retry(runs_dir, store):
    run, backfill = _mk_backfill(runs_dir, store, spec=_spec())
    run("r1", 42, kind="transient")
    assert backfill() == BackfillSummary()
    assert store.all() == []


def test_backfill_skips_trigger_without_key(runs_dir, store):
    """Trigger without a canonical key (manual) → no chain, not even skipped."""
    run, backfill = _mk_backfill(runs_dir, store)
    _write_run(
        runs_dir,
        {
            "id": "r1",
            "trigger": "manual",
            "status": "fail",
            "failure_kind": "transient",
            "started": "2026-01-01T00:00:00+00:00",
        },
    )
    assert backfill() == BackfillSummary()
    assert store.all() == []


def test_backfill_skips_error_spec(runs_dir, store):
    _write_run(
        runs_dir,
        {
            "id": "r1",
            "loop": "l",
            "trigger": "on_issue:#42",
            "status": "fail",
            "failure_kind": "transient",
            "started": "2026-01-01T00:00:00+00:00",
        },
    )
    assert backfill_chains(projects={"p": {"_error": "broken"}}, store=store, now=NOW) == BackfillSummary()
    assert store.all() == []


def test_backfill_pending_chain_starts_with_scheduler(due_env, runs_dir, monkeypatch):
    """End-to-end: the backfill creates a staggered chain, a later tick starts the attempt."""
    store = due_env["store"]
    _write_run(
        runs_dir,
        {
            "id": "r1",
            "status": "fail",
            "trigger": "on_issue:#42",
            "failure_kind": "interrupted",
            "started": "2026-01-01T00:00:00+00:00",
            "finished": "2026-01-01T00:10:00+00:00",
        },
    )
    assert backfill_chains(projects=due_env["projects"], store=store, now=NOW) == BackfillSummary(pending=1)
    assert store.get("p", "l", ISSUE_KEY).next_attempt_at == (NOW + BACKFILL_STAGGER).isoformat()
    assert start_due_attempts(due_env["projects"]) == []
    monkeypatch.setattr(config, "utcnow", lambda: NOW + BACKFILL_STAGGER)
    assert len(start_due_attempts(due_env["projects"])) == 1
    assert store.get("p", "l", ISSUE_KEY).is_claimed


def test_backfill_multiple_old_runs_get_full_budget(due_env, runs_dir, monkeypatch):
    """Several failed legacy runs (``attempt`` 0 or missing) do not count against
    the budget: one chain with the last run as ``last_run_id``, and the first
    attempt of the first tick is attempt 1 — the full ``max`` budget."""
    from fabrikant.runs import get_run

    store = due_env["store"]
    started = []
    monkeypatch.setattr(retry_chains, "get_run", get_run)  # really read legacy runs
    monkeypatch.setattr(retry_chains, "_attempt_vars", lambda key, *a, **kw: _AttemptVars({"issue_number": 42}))
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: _FakeClaim())
    monkeypatch.setattr("fabrikant.engine.run_loop", lambda *a, **k: started.append(k) or {})
    _write_run(
        runs_dir,
        {
            "id": "r1",
            "status": "fail",
            "trigger": "on_issue:#42",
            "failure_kind": "interrupted",
            "attempt": 0,
            "started": "2026-01-01T00:00:00+00:00",
            "finished": "2026-01-01T00:10:00+00:00",
        },
    )
    _write_run(
        runs_dir,
        {
            "id": "r2",
            "status": "fail",
            "trigger": "on_issue:#42",
            "failure_kind": "transient",
            "started": "2026-01-01T01:00:00+00:00",
            "finished": "2026-01-01T01:10:00+00:00",
        },
    )
    assert backfill_chains(projects=due_env["projects"], store=store, now=NOW) == BackfillSummary(pending=1)
    chain = store.get("p", "l", ISSUE_KEY)
    assert chain.last_run_id == "r2"
    monkeypatch.setattr(config, "utcnow", lambda: NOW + BACKFILL_STAGGER)
    assert len(start_due_attempts(due_env["projects"])) == 1
    due_env["submitted"][0]()
    assert (started[0]["attempt"], started[0]["retry_of"]) == (1, "r2")


def test_backfill_pending_chain_for_gone_trigger_dismisses_on_first_tick(due_env, runs_dir, monkeypatch):
    """The trigger no longer exists (issue closed, PR merged): the backfill still
    creates a `pending` chain (it does not query GitHub), but the first tick's
    attempt files it as `dismissed`."""
    store = due_env["store"]
    monkeypatch.setattr(
        retry_chains, "_attempt_vars", lambda key, *a, **kw: _AttemptVars(None, dismissed=True)
    )  # issue closed
    _write_run(
        runs_dir,
        {
            "id": "r1",
            "status": "fail",
            "trigger": "on_issue:#42",
            "failure_kind": "interrupted",
            "started": "2026-01-01T00:00:00+00:00",
            "finished": "2026-01-01T00:10:00+00:00",
        },
    )
    assert backfill_chains(projects=due_env["projects"], store=store, now=NOW) == BackfillSummary(pending=1)
    monkeypatch.setattr(config, "utcnow", lambda: NOW + BACKFILL_STAGGER)
    assert len(start_due_attempts(due_env["projects"])) == 1
    due_env["submitted"][0]()  # worker queries GitHub
    chain = store.get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.claimed_run_id) == (ChainState.DISMISSED, "")


def test_backfill_defaults_load_from_environment(monkeypatch, runs_dir):
    """Without arguments: specs, store (``state/retry-chains.json``) and time from the environment."""
    _write_run(
        runs_dir,
        {
            "id": "r1",
            "status": "fail",
            "trigger": "on_issue:#42",
            "failure_kind": "transient",
            "started": "2026-01-01T00:00:00+00:00",
            "finished": "2026-01-01T00:10:00+00:00",
        },
    )
    monkeypatch.setattr(retry_chains, "load_projects", lambda: {"p": _spec(loop_retry={"max": 3})})
    monkeypatch.setattr(config, "utcnow", lambda: NOW)
    assert backfill_chains() == BackfillSummary(pending=1)
    chain = ChainStore().get("p", "l", ISSUE_KEY)
    assert (chain.state, chain.last_run_id) == (ChainState.PENDING, "r1")


def test_backfill_ignores_runs_of_loops_without_retry(runs_dir, store):
    """Runs of a loop without a retry policy are ignored (not even skipped)."""
    spec = _spec(loop_retry={"max": 3})
    spec["loops"]["other"] = {"triggers": [{"type": "on_issue", "repo": "owner/repo"}]}
    _write_run(
        runs_dir,
        {
            "id": "r1",
            "loop": "other",
            "trigger": "on_issue:#42",
            "status": "fail",
            "failure_kind": "transient",
            "started": "2026-01-01T00:00:00+00:00",
        },
    )
    _write_run(
        runs_dir,
        {
            "id": "r2",
            "trigger": "on_issue:#43",
            "status": "fail",
            "failure_kind": "transient",
            "started": "2026-01-01T00:00:00+00:00",
        },
    )
    assert backfill_chains(projects={"p": spec}, store=store, now=NOW) == BackfillSummary(pending=1)
    assert store.get("p", "l", "issue:owner/repo#42") is None  # wrong loop
    assert store.get("p", "l", "issue:owner/repo#43") is not None


# ---------------------------------------------------------------- Helper classes
class _FakePool:
    def __init__(self, submitted):
        self._submitted = submitted

    def submit(self, fn):
        self._submitted.append(fn)
        return None


class _FakeClaim:
    scope = "scope"

    def release(self):
        pass


# ---------------------------------------------------------------- Engine: chain key in the record
def test_init_record_prefers_chain_key(runs_dir, projects_dir):
    """An attempt carries its chain's key, not the one from the changed spec."""
    from fabrikant import engine
    from fabrikant.engine import RunStart

    spec = {
        "_path": str(projects_dir / "none.yaml"),
        "loops": {"l": {"triggers": [{"type": "cron", "cron": "30 * * * *"}]}},
    }
    rec, _, _ = engine._init_record(
        spec, {}, RunStart("p", "l", trigger="cron", run_id="r1", chain_key="cron:0 * * * *"), runs_dir
    )
    assert rec["trigger_key"] == "cron:0 * * * *"
    rec, _, _ = engine._init_record(spec, {}, RunStart("p", "l", trigger="cron", run_id="r2"), runs_dir)
    assert rec["trigger_key"] == "cron:30 * * * *"


def test_retry_attempt_carries_previous_note_and_origin(due_env, monkeypatch):
    """A retry preserves the previous run's prompt note and origin (an MCP note stays untrusted)."""
    from fabrikant.retry.attempts import _Attempt

    store = due_env["store"]
    previous = {
        "id": "r1",
        "project": "p",
        "loop": "l",
        "trigger": "mcp",
        "started_by": "mcp",
        "note": "DISPLAY",
        "note_origin": "mcp",
        "vars": {"note": "MCP NOTE"},
    }
    monkeypatch.setattr(retry_chains, "get_run", lambda rid, proj: previous if rid == "r1" else None)
    monkeypatch.setattr(retry_chains, "_attempt_vars", lambda key, *a, **kw: _AttemptVars({"issue_number": 7}))
    calls = []
    monkeypatch.setattr("fabrikant.engine.run_loop", lambda *a, **k: calls.append(k) or {})
    monkeypatch.setattr("fabrikant.runs.claim_run", lambda *a, **k: _FakeClaim())
    _write_chain(store, key=CRON_KEY, last_run_id="r1", next_attempt_at=_PAST)
    start_due_attempts()
    due_env["submitted"][0]()
    assert calls[0]["note"] == "DISPLAY"
    assert calls[0]["operator_note"] == "MCP NOTE"
    assert calls[0]["note_origin"] == "mcp"

    # Dispatcher enqueue path records the same note and origin in the queued record.
    queued = []
    monkeypatch.setattr("fabrikant.engine._write_queued_record", lambda *a, **k: queued.append((a, k)) or None)
    chain = RetryChain(project="p", loop="l", trigger_key=CRON_KEY, state=ChainState.PENDING, last_run_id="r1")
    _Attempt(chain, "r2", 1).enqueue()
    args, kwargs = queued[0]
    assert args[3] == "cron" and args[4] == "DISPLAY"
    assert kwargs["operator_note"] == "MCP NOTE" and kwargs["note_origin"] == "mcp"
