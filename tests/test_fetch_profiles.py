"""Tests for access profiles + one-time grants (ADR 0060, stages 3–4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from fabrikant.fetch.profiles import (
    AccessProfile,
    FetchProfile,
    Grant,
    GrantStore,
    fetcher_config_for,
    is_readonly_credential,
    is_write_credential,
    parse_access_spec,
    profile_names_for_loop,
    resolve_profiles,
    validate_access_spec,
)

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)

SPEC = {
    "access": {
        "research-web": {
            "fetch": {
                "approved_domains": ["arxiv.org", "docs.python.org"],
                "limits": {"fetches_per_session": 40, "queries_per_session": 15},
            }
        },
        "langfuse-ro": {
            "egress": ["langfuse.example.internal"],
            "env": {"LANGFUSE_SECRET_KEY": "langfuse-ro", "LANGFUSE_RO": "langfuse-ro"},
        },
        "dangerous-write": {
            "egress": ["ci.example.internal"],
            "env": {"CI_DEPLOY_TOKEN": "ci-write", "CI_RO_KEY": "ci-ro"},
        },
    },
    "loops": {
        "develop": {"access": ["langfuse-ro"]},
        "conflicted": {"access": ["research-web", "dangerous-write"]},
    },
    "relay": {"access": ["research-web"]},
}


# --- FetchProfile --------------------------------------------------------------
def test_fetch_profile_from_dict():
    fp = FetchProfile.from_dict({"approved_domains": ["a.org"], "limits": {"fetches_per_session": 10}})
    assert fp is not None
    assert fp.approved_domains == ("a.org",)
    assert fp.fetches_per_session == 10
    assert fp.queries_per_session == 15  # default
    assert fp.has_classifier is False


def test_fetch_profile_defaults_and_bad():
    assert FetchProfile.from_dict(None) is None
    assert FetchProfile.from_dict("x") is None
    fp = FetchProfile.from_dict({})
    assert fp is not None
    assert fp.approved_domains == ()
    assert fp.fetches_per_session == 40
    # bool instead of int → default
    assert FetchProfile.from_dict({"limits": {"fetches_per_session": True}}).fetches_per_session == 40


def test_fetch_profile_classifier_flag():
    assert FetchProfile.from_dict({"classifier": {"connection": "x"}}).has_classifier is True
    assert FetchProfile.from_dict({}).has_classifier is False


# --- AccessProfile -------------------------------------------------------------
def test_access_profile_full():
    ap = AccessProfile.from_dict(SPEC["access"]["langfuse-ro"] | {"name": "langfuse-ro"})
    assert ap is not None
    assert ap.name == "langfuse-ro"
    assert ap.egress == ("langfuse.example.internal",)
    assert ap.env == {"LANGFUSE_SECRET_KEY": "langfuse-ro", "LANGFUSE_RO": "langfuse-ro"}
    assert ap.fetch is None
    assert ap.to_dict()["egress"] == ["langfuse.example.internal"]


def test_access_profile_requires_name():
    assert AccessProfile.from_dict({"egress": ["x"]}) is None  # no name
    assert AccessProfile.from_dict(None) is None
    assert AccessProfile.from_dict({"name": "  "}) is None


def test_carries_write_credentials():
    ro = AccessProfile.from_dict({"name": "ro", "env": {"LANGFUSE_RO": "c"}})
    wr = AccessProfile.from_dict({"name": "wr", "env": {"DEPLOY_TOKEN": "c"}})
    assert ro is not None and ro.carries_write_credentials() is False
    assert wr is not None and wr.carries_write_credentials() is True


# --- Credential heuristic -------------------------------------------------------
def test_credential_heuristics():
    assert is_readonly_credential("LANGFUSE_RO")
    assert is_readonly_credential("CI_RO_KEY")
    assert not is_readonly_credential("LANGFUSE_SECRET_KEY")
    # secret + non-RO → write
    assert is_write_credential("DEPLOY_TOKEN")
    assert is_write_credential("CI_DEPLOY_TOKEN")
    # secret + RO → not write
    assert not is_write_credential("LANGFUSE_RO")
    # no secret → not write
    assert not is_write_credential("LOG_LEVEL")


# --- Spec parsing & resolution --------------------------------------------------
def test_parse_access_spec():
    profs = parse_access_spec(SPEC)
    assert set(profs) == {"research-web", "langfuse-ro", "dangerous-write"}
    assert profs["research-web"].fetch is not None
    assert profs["langfuse-ro"].egress == ("langfuse.example.internal",)
    assert parse_access_spec(None) == {}
    assert parse_access_spec({"access": "nope"}) == {}
    assert parse_access_spec({}) == {}


def test_profile_names_for_loop():
    assert profile_names_for_loop(SPEC, "develop") == ["langfuse-ro"]
    assert profile_names_for_loop(SPEC, "relay") == ["research-web"]  # special case
    assert profile_names_for_loop(SPEC, "ghost") == []
    assert profile_names_for_loop(None, "develop") == []


def test_resolve_profiles_skips_undefined():
    spec = {"access": {"a": {"fetch": {"approved_domains": ["x"]}}}, "loops": {"L": {"access": ["a", "ghost"]}}}
    got = resolve_profiles(spec, "L")
    assert [p.name for p in got] == ["a"]  # ghost is omitted


# --- Validation (egress + fetch with write credentials) ------------------------
def test_validate_no_conflict_on_ro_creds():
    # develop: only langfuse-ro (RO) → no fetch + no write → clean
    spec = {"access": SPEC["access"], "loops": {"develop": {"access": ["langfuse-ro"]}}}
    assert validate_access_spec(spec) == []


def test_validate_conflict_on_write_creds():
    # conflicted: research-web (fetch) + dangerous-write (egress + write) → conflict
    problems = validate_access_spec(SPEC)
    assert len(problems) == 1
    assert "conflicted" in problems[0]
    assert "fetch profile" in problems[0]


def test_validate_ignores_ro_egress_with_fetch():
    # fetch + egress, but the egress carries only RO credentials → NO conflict
    spec = {
        "access": {
            "web": {"fetch": {"approved_domains": ["a"]}},
            "ro": {"egress": ["x"], "env": {"RO_KEY": "c"}},
        },
        "loops": {"L": {"access": ["web", "ro"]}},
    }
    assert validate_access_spec(spec) == []


def test_validate_conflict_on_mapping_form_access():
    # The mapping form (ADR 0060 §4a) names granted/forbidden per profile: granted still conflicts.
    spec = {
        "access": SPEC["access"],
        "loops": {
            "L": {"access": {"research-web": "granted", "dangerous-write": "granted"}},
            "forbidden": {"access": {"research-web": "granted", "dangerous-write": "forbidden"}},
        },
    }
    problems = validate_access_spec(spec)
    assert len(problems) == 1
    assert "L" in problems[0] and "fetch profile" in problems[0]


# --- Fetcher wiring -------------------------------------------------------------
def test_fetcher_config_union_and_min():
    spec = {
        "access": {
            "a": {"fetch": {"approved_domains": ["x.org"], "limits": {"fetches_per_session": 20}}},
            "b": {"fetch": {"approved_domains": ["y.org", "x.org"], "limits": {"queries_per_session": 5}}},
        },
        "loops": {"L": {"access": ["a", "b"]}},
    }
    cfg = fetcher_config_for(resolve_profiles(spec, "L"))
    assert cfg["approved_domains"] == ["x.org", "y.org"]  # Union
    assert cfg["fetches_per_session"] == 20  # min(20, 40)
    assert cfg["queries_per_session"] == 5  # min(15, 5)


def test_fetcher_config_no_fetch_profile():
    assert fetcher_config_for([AccessProfile(name="x", egress=("y",))])["approved_domains"] == []
    assert fetcher_config_for([])["approved_domains"] == []


# --- Grant ---------------------------------------------------------------------
def test_grant_time_expiry():
    g = Grant(profile_name="p", item="PR #1", granted_at=NOW, expires_at=NOW + timedelta(hours=24))
    assert g.is_active(NOW + timedelta(hours=1))
    assert not g.is_active(NOW + timedelta(hours=25))


def test_grant_session_expiry():
    g = Grant(profile_name="p", item="RT #2", granted_at=NOW, max_sessions=2)
    assert g.is_active(NOW)
    g.record_use()
    g.record_use()
    assert not g.is_active(NOW)  # 2/2 used up


def test_grant_roundtrip():
    g = Grant(
        profile_name="p",
        item="PR #1",
        granted_at=NOW,
        expires_at=NOW + timedelta(hours=24),
        max_sessions=3,
        used_sessions=1,
    )
    back = Grant.from_dict(g.to_dict())
    assert back is not None
    assert back.profile_name == "p" and back.max_sessions == 3 and back.used_sessions == 1
    assert back.expires_at == g.expires_at
    assert Grant.from_dict({"profile_name": "p"}) is None  # no item
    assert Grant.from_dict({"item": "x"}) is None  # no profile_name
    assert Grant.from_dict("x") is None


# --- GrantStore ----------------------------------------------------------------
def test_grant_store_lifecycle():
    store = GrantStore()
    assert store.active_profile_names(NOW) == set()
    store.grant("research-web", "PR #123", now=NOW, ttl_hours=24)
    assert store.active_profile_names(NOW) == {"research-web"}
    # develop does not statically have research-web, but via a grant:
    eff = [p.name for p in store.effective_profiles(SPEC, "develop", NOW)]
    assert eff == ["langfuse-ro", "research-web"]
    # expiry:
    assert "research-web" not in store.active_profile_names(NOW + timedelta(hours=25))


def test_grant_store_record_usage():
    store = GrantStore()
    store.grant("p", "PR #1", now=NOW, max_sessions=1)
    assert store.record_usage("p", "PR #1", NOW) is True
    # max_sessions=1 → inactive after 1 use
    assert store.record_usage("p", "PR #1", NOW) is False  # no active grant anymore
    # wrong item → False
    store2 = GrantStore()
    store2.grant("p", "PR #9", now=NOW, max_sessions=5)
    assert store2.record_usage("p", "PR #1", NOW) is False


def test_grant_store_roundtrip():
    store = GrantStore()
    store.grant("research-web", "PR #123", now=NOW, ttl_hours=24, max_sessions=3)
    back = GrantStore.from_dict(store.to_dict())
    assert back is not None
    assert len(back.grants) == 1
    assert back.grants[0].profile_name == "research-web"
    assert back.grants[0].max_sessions == 3
    assert GrantStore.from_dict(None) is None
    assert GrantStore.from_dict({}) is None  # no grants


def test_grant_requires_a_bound():
    # M12: grants are time-limited — a bound is required.
    store = GrantStore()
    with pytest.raises(ValueError):
        store.grant("p", "PR #1", now=NOW)
    g = store.grant("p", "PR #1", now=NOW, ttl_hours=1)
    assert g.expires_at is not None
    g2 = store.grant("p", "PR #2", now=NOW, max_sessions=3)
    assert g2.max_sessions == 3


def test_grant_naive_datetime_is_utc():
    # M1: naive datetimes are interpreted as UTC — an aware/naive comparison never crashes.
    g = Grant.from_dict(
        {"profile_name": "p", "item": "PR #1", "granted_at": "2026-11-22T10:00:00", "expires_at": "2026-11-23T10:00:00"}
    )
    assert g is not None
    assert g.expires_at is not None and g.expires_at.tzinfo is not None
    assert g.is_active(datetime(2026, 11, 22, 12, 0, tzinfo=UTC))  # no TypeError
    assert not g.is_active(datetime(2026, 11, 24, 12, 0, tzinfo=UTC))


def test_public_key_is_not_write_credential():
    # M9: public marker → not a write credential, even if "key" occurs in it.
    assert not is_write_credential("PUBLIC_KEY")
    assert not is_write_credential("GITHUB_READ_ONLY_TOKEN")
    # real secrets remain write credentials.
    assert is_write_credential("DEPLOY_TOKEN")


# ---------------------------------------------------------------- loop access as a mapping (§4a, ADR 0095)
from fabrikant.fetch.profiles import (  # noqa: E402
    BUILTIN_PROFILES,
    FORBIDDEN,
    GRANTED,
    MEMORY_READ,
    access_state,
    loop_access,
    validate_loop_access,
)

_MAPPED = {
    "access": {"web": {"fetch": {"approved_domains": ["a.org"]}}, "ro": {"egress": ["x.internal"]}},
    "loops": {
        "listed": {"access": ["web"]},
        "mapped": {"access": {"web": "granted", "ro": "forbidden", MEMORY_READ: "forbidden"}},
        "plain": {},
    },
    "relay": {"access": {"web": "Granted"}},
}


def test_the_list_form_grants_and_the_mapping_form_names_a_state():
    assert loop_access(["web", "ro"]) == {"web": GRANTED, "ro": GRANTED}
    assert loop_access({"web": "Granted ", "ro": "forbidden"}) == {"web": GRANTED, "ro": FORBIDDEN}
    assert loop_access(None) == {} and loop_access(42) == {}
    assert profile_names_for_loop(_MAPPED, "listed") == ["web"]
    assert profile_names_for_loop(_MAPPED, "mapped") == ["web"]
    assert profile_names_for_loop(_MAPPED, "relay") == ["web"]


def test_built_in_profiles_are_granted_unless_forbidden():
    assert BUILTIN_PROFILES[MEMORY_READ] == GRANTED
    loops = _MAPPED["loops"]
    assert access_state(loops["plain"], MEMORY_READ) == GRANTED
    assert access_state(loops["listed"], MEMORY_READ) == GRANTED
    assert access_state(loops["mapped"], MEMORY_READ) == FORBIDDEN
    assert access_state(loops["plain"], "web") == FORBIDDEN  # a project profile is never granted by default
    assert access_state("not a loop", MEMORY_READ) == GRANTED


def test_loop_access_validation(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    assert validate_loop_access(_MAPPED) == []
    bad = {
        "access": {MEMORY_READ: {"egress": ["x"]}},
        "loops": {
            "a": {"access": {"web": "ask"}},
            "b": {"access": {MEMORY_READ: "maybe"}},
            "c": {"access": ["nowhere"]},
            "d": "not a loop",
        },
    }
    problems = validate_loop_access(bad)
    assert len(problems) == 4
    assert any("built-in profile" in p for p in problems)
    assert any("loops.a.access.web" in p and "reserved" in p for p in problems)
    assert any("loops.b.access.memory-read" in p and "'maybe'" in p for p in problems)
    assert any("loops.c.access.nowhere" in p for p in problems)
    assert validate_loop_access("x") == []
