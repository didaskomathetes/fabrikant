"""Trigger health: rejected credentials degrade the project, alert once, recover on success."""

import json

import pytest

import fabrikant
from fabrikant import trigger_health
from fabrikant.hosting import HostingRefused
from fabrikant.hosting.compat import CompatProvider
from fabrikant.steps import notify


def _auth_error(status: int) -> HostingRefused:
    return HostingRefused(status, f"HTTP {status}")


class _FakeProvider:
    """Hosting provider whose issue listing either raises or returns a fixed list."""

    def __init__(self, error: Exception | None = None):
        self.error = error
        self.calls = 0

    def has_credentials(self) -> bool:
        return True

    def list_issues(self, *args, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return []

    def list_prs(self, *args, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return []


def _check(monkeypatch, provider, spec=None):
    sched = fabrikant.Scheduler()
    monkeypatch.setattr(fabrikant.scheduler, "get_provider", lambda *a, **k: provider)
    sched._check_issue("p", "l", spec or {"github": "o/r"}, {"repo": "o/r", "poll": 0})
    return sched


def _check_pr(monkeypatch, provider, spec=None):
    sched = fabrikant.Scheduler()
    monkeypatch.setattr(fabrikant.scheduler, "get_provider", lambda *a, **k: provider)
    sched._check_pr("p", "l", spec or {"github": "o/r"}, {"repo": "o/r", "poll": 0})
    return sched


def test_auth_status_reads_the_normalized_port_error():
    assert trigger_health.auth_status(_auth_error(401)) == 401
    assert trigger_health.auth_status(_auth_error(403)) == 403
    assert trigger_health.auth_status(ValueError("boom")) is None
    # Only a rejected credential is an outage; a port error carrying another status is not.
    assert trigger_health.auth_status(_auth_error(500)) is None


def test_auth_status_ignores_raw_http_errors():
    """The core classifies the port error, not an HTTP status (ADR 0076 decision 2)."""
    import urllib.error
    from email.message import Message

    raw = urllib.error.HTTPError("u", 401, "Unauthorized", Message(), None)
    assert trigger_health.auth_status(raw) is None


def test_auth_status_ignores_a_hosting_refused_in_the_context():
    """Only the top-level exception is classified: a non-auth error that merely carries a
    HostingRefused in its ``__context__`` is not a credential rejection (ADR 0077 decision 4)."""
    try:
        try:
            raise _auth_error(401)
        except HostingRefused as refused:
            raise ValueError("cleanup failed") from refused
    except ValueError as e:
        assert isinstance(e.__context__, HostingRefused)  # the precondition (cause + context)
        assert trigger_health.auth_status(e) is None


def test_raw_http_401_from_a_plugin_provider_degrades(monkeypatch):
    """A plugin provider that leaks the raw HTTP error still degrades: the
    compatibility adapter translates a rejected credential into the port error
    (ADR 0076 decision 2) — the scheduler itself never reads a raw HTTP error."""
    import urllib.error
    from email.message import Message

    class _RawProvider:
        """A legacy adapter (no Provider contract): raises raw HTTP errors."""

        name = "raw"

        def has_credentials(self) -> bool:
            return True

        def list_issues(self, *args, **kwargs):
            raise urllib.error.HTTPError("https://host/repos/o/r/issues", 401, "Unauthorized", Message(), None)

        def list_prs(self, *args, **kwargs):
            raise urllib.error.HTTPError("https://host/repos/o/r/pulls", 401, "Unauthorized", Message(), None)

    raw = urllib.error.HTTPError("u", 401, "Unauthorized", Message(), None)
    assert trigger_health.auth_status(raw) is None  # the scheduler ignores raw errors
    provider = CompatProvider(_RawProvider())
    with pytest.raises(HostingRefused):
        provider.list_issues("o/r")  # the compat adapter translates
    _check(monkeypatch, provider)

    assert trigger_health.is_degraded("p")
    assert trigger_health.entries("p")[0].status == 401


def test_raw_http_error_from_an_injected_provider_is_normalized(monkeypatch):
    """The scheduler wraps every poll provider behind the port, so a fake/plugin
    provider that leaks a raw 401 still degrades (ADR 0076/0077)."""
    import urllib.error
    from email.message import Message

    class _RawProvider:
        """A minimal fake without the ``Provider`` contract (no has_credentials)."""

        def list_issues(self, *args, **kwargs):
            raise urllib.error.HTTPError("https://host/repos/o/r/issues", 401, "Unauthorized", Message(), None)

        def list_prs(self, *args, **kwargs):
            raise urllib.error.HTTPError("https://host/repos/o/r/pulls", 401, "Unauthorized", Message(), None)

    _check(monkeypatch, _RawProvider())

    assert trigger_health.is_degraded("p")
    assert trigger_health.entries("p")[0].status == 401


def test_raw_http_rate_limited_403_does_not_degrade(monkeypatch):
    """A 403 rate limit is transient, not a rejected credential (GitHub uses 403 for both)."""
    import urllib.error
    from email.message import Message

    headers = Message()
    headers["X-RateLimit-Remaining"] = "0"
    raw = urllib.error.HTTPError("https://api.github.com/repos/o/r/issues", 403, "rate limited", headers, None)
    _check(monkeypatch, _FakeProvider(raw))

    assert not trigger_health.is_degraded("p")


def test_401_degrades_once_and_logs_trigger_repo_status(monkeypatch, logs):
    provider = _FakeProvider(_auth_error(401))
    _check(monkeypatch, provider)

    degraded = trigger_health.entries("p")
    assert len(degraded) == 1
    outage = degraded[0]
    assert (outage.trigger, outage.repo, outage.status) == ("on_issue", "o/r", 401)
    assert trigger_health.is_degraded("p")

    out = logs()
    assert "on_issue" in out and "o/r" in out and "401" in out

    # The second failed poll is still in the same outage: no duplicate state.
    _check(monkeypatch, provider)
    assert trigger_health.entries("p") == degraded


def test_pr_trigger_degrades_and_recovers(monkeypatch):
    _check_pr(monkeypatch, _FakeProvider(_auth_error(403)))
    assert [e.trigger for e in trigger_health.entries("p")] == ["on_pr"]

    _check_pr(monkeypatch, _FakeProvider())
    assert not trigger_health.is_degraded("p")


def test_success_clears_degraded_state(monkeypatch):
    _check(monkeypatch, _FakeProvider(_auth_error(403)))
    assert trigger_health.is_degraded("p")

    _check(monkeypatch, _FakeProvider())
    assert not trigger_health.is_degraded("p")
    assert trigger_health.entries("p") == []


def test_notify_sends_once_per_outage(monkeypatch):
    posts: list[str] = []
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: (posts.append(url) or 200, "ok"))
    spec = {"github": "o/r", "notify": {"slack": "https://hooks.example/x"}}
    provider = _FakeProvider(_auth_error(401))

    _check(monkeypatch, provider, spec)
    _check(monkeypatch, provider, spec)
    assert len(posts) == 1  # one alert for the outage, not one per poll

    _check(monkeypatch, _FakeProvider(), spec)  # recovery
    _check(monkeypatch, provider, spec)  # a new outage alerts again
    assert len(posts) == 2


def test_non_auth_error_does_not_degrade(monkeypatch):
    _check(monkeypatch, _FakeProvider(ValueError("boom")))
    assert not trigger_health.is_degraded("p")


def test_alert_deduped_per_repo_across_loops(monkeypatch):
    """The broken thing is the repo credential: two loops on one repo send ONE alert
    (ADR 0077). A second repo alerts on its own; recovery re-arms the repo."""
    posts: list[str] = []
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: (posts.append(url) or 200, "ok"))
    spec = {"github": "o/r", "notify": {"slack": "https://hooks.example/x"}}

    _check(monkeypatch, _FakeProvider(_auth_error(401)), spec)  # loop l, repo o/r
    sched = fabrikant.Scheduler()
    monkeypatch.setattr(fabrikant.scheduler, "get_provider", lambda *a, **k: _FakeProvider(_auth_error(401)))
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda *a, **k: None)
    sched._check_pr("p", "other", spec, {"repo": "o/r", "poll": 0, "type": "on_pr"})
    assert len(posts) == 1  # second loop, same repo → no second alert

    sched._check_issue("p", "third", spec, {"repo": "other/r", "poll": 0})
    assert len(posts) == 2  # different repo → its own alert

    _check(monkeypatch, _FakeProvider(), spec)  # recovery of loop l ...
    sched._check_pr("p", "other", spec, {"repo": "o/r", "poll": 0, "type": "on_pr"})  # ... and of loop other
    # both degraded triggers of the repo recovered → the repo's alert memory re-arms
    _check(monkeypatch, _FakeProvider(_auth_error(401)), spec)
    assert len(posts) == 3  # a new outage of the same repo alerts again


def test_stale_entries_are_pruned(monkeypatch, tmp_path):
    """An entry of a removed project/loop ends after the TTL instead of staying
    degraded forever (ADR 0077)."""
    from datetime import UTC, datetime, timedelta

    old = (datetime.now(UTC) - timedelta(days=31)).isoformat(timespec="seconds")
    path = trigger_health.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "p/l/on_issue": trigger_health.DegradedTrigger(
                    project="p", loop="l", trigger="on_issue", repo="o/r", status=401, since=old
                ).to_dict(),
                trigger_health.REPO_ALERTS_KEY: {"o/r": old},
            }
        ),
        encoding="utf-8",
    )
    assert trigger_health.entries("p") == []  # pruned on load
    trigger_health.record_failure("p", "l", "on_issue", "o/r", 401)
    assert len(trigger_health.entries("p")) == 1  # the new outage alerted again


def test_prune_keeps_fresh_repo_alerts_drops_only_stale(monkeypatch, tmp_path):
    """A stale repo-alert is pruned per-repo; a fresh one survives, so an ongoing
    outage on the fresh repo does not re-alert (ADR 0077: one alert per outage)."""
    from datetime import UTC, datetime, timedelta

    stale = (datetime.now(UTC) - timedelta(days=31)).isoformat(timespec="seconds")
    fresh = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
    path = trigger_health.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({trigger_health.REPO_ALERTS_KEY: {"o/stale": stale, "o/fresh": fresh}}),
        encoding="utf-8",
    )
    with trigger_health._lock:
        alerts = trigger_health._load().get(trigger_health.REPO_ALERTS_KEY, {})
    assert "o/fresh" in alerts and "o/stale" not in alerts  # per-repo prune, not all-or-nothing
    # The fresh repo's alert memory is intact: a new outage there does NOT re-alert.
    assert trigger_health.record_failure("p", "l1", "on_issue", "o/fresh", 401) is False
    # The stale repo's memory is gone: a new outage there alerts again (distinct trigger key).
    assert trigger_health.record_failure("p", "l2", "on_issue", "o/stale", 401) is True


def test_record_failure_no_alert_when_trigger_entry_exists_but_repo_memory_absent(monkeypatch, tmp_path):
    """A per-trigger entry without the repo-alert memory does not re-alert: the trigger is
    already known degraded, and the alert is deduped per repo, not per trigger."""
    from datetime import UTC, datetime, timedelta

    now = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
    path = trigger_health.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "p/l/on_issue": trigger_health.DegradedTrigger(
                    project="p", loop="l", trigger="on_issue", repo="o/r", status=401, since=now
                ).to_dict()
            }
        ),
        encoding="utf-8",
    )
    assert trigger_health.record_failure("p", "l", "on_issue", "o/r", 401) is False


def test_ongoing_outage_older_than_ttl_stays_one_outage_without_alert(monkeypatch, tmp_path):
    """The TTL counts from the last failure, not from ``since``: an outage that keeps
    failing past 30 days keeps its original start and does not alert again (ADR 0077)."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    since = (now - timedelta(days=40)).isoformat(timespec="seconds")
    refreshed = (now - timedelta(days=1)).isoformat(timespec="seconds")
    recent_alert = (now - timedelta(days=1)).isoformat(timespec="seconds")
    path = trigger_health.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "p/l/on_issue": trigger_health.DegradedTrigger(
                    project="p",
                    loop="l",
                    trigger="on_issue",
                    repo="o/r",
                    status=401,
                    since=since,
                    updated_at=refreshed,
                ).to_dict(),
                trigger_health.REPO_ALERTS_KEY: {"o/r": recent_alert},
            }
        ),
        encoding="utf-8",
    )

    before = datetime.now(UTC).isoformat(timespec="seconds")
    assert trigger_health.record_failure("p", "l", "on_issue", "o/r", 403) is False
    [entry] = trigger_health.entries("p")
    assert entry.since == since  # original outage start stays visible
    assert entry.status == 403
    assert entry.updated_at >= before  # last recorded failure refreshed
    assert len(trigger_health.entries("p")) == 1


def test_stale_entry_and_repo_alert_disappear_after_ttl_without_failure(monkeypatch, tmp_path):
    """An entry with a fresh ``since`` but no recorded failure for 30 days is orphaned:
    the TTL counts from ``updated_at`` and drops both it and its repo's alert memory."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    recent_since = (now - timedelta(days=1)).isoformat(timespec="seconds")
    stale_update = (now - timedelta(days=31)).isoformat(timespec="seconds")
    path = trigger_health.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "p/l/on_issue": trigger_health.DegradedTrigger(
                    project="p",
                    loop="l",
                    trigger="on_issue",
                    repo="o/r",
                    status=401,
                    since=recent_since,
                    updated_at=stale_update,
                ).to_dict(),
                trigger_health.REPO_ALERTS_KEY: {"o/r": stale_update},
            }
        ),
        encoding="utf-8",
    )

    assert trigger_health.entries("p") == []
    assert trigger_health.record_failure("p", "l", "on_issue", "o/r", 401) is True  # alerts again


def test_old_state_without_updated_at_reads_and_updates_on_next_failure(monkeypatch, tmp_path):
    """A state file from before ``updated_at`` exists stays readable: its ``since``
    counts for the TTL, and the next failure records ``updated_at`` without moving start."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    since = (now - timedelta(days=10)).isoformat(timespec="seconds")
    path = trigger_health.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "p/l/on_issue": {
                    "project": "p",
                    "loop": "l",
                    "trigger": "on_issue",
                    "repo": "o/r",
                    "status": 401,
                    "since": since,
                },
                trigger_health.REPO_ALERTS_KEY: {"o/r": since},
            }
        ),
        encoding="utf-8",
    )

    [loaded] = trigger_health.entries("p")
    assert loaded.since == since and loaded.updated_at == since

    before = datetime.now(UTC).isoformat(timespec="seconds")
    assert trigger_health.record_failure("p", "l", "on_issue", "o/r", 401) is False
    raw = json.loads(path.read_text(encoding="utf-8"))
    entry = raw["p/l/on_issue"]
    assert entry["since"] == since  # outage start preserved
    assert entry["updated_at"] >= before
    assert raw[trigger_health.REPO_ALERTS_KEY]["o/r"] >= before


def test_record_failure_refreshes_repo_alert_memory(monkeypatch, tmp_path):
    """Per-repo alert memory is refreshed on every recorded failure while it exists,
    so an ongoing outage does not lose its dedup marker at the 30-day mark."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    old_alert = (now - timedelta(days=20)).isoformat(timespec="seconds")
    recent_update = (now - timedelta(days=1)).isoformat(timespec="seconds")
    path = trigger_health.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "p/l/on_issue": trigger_health.DegradedTrigger(
                    project="p",
                    loop="l",
                    trigger="on_issue",
                    repo="o/r",
                    status=401,
                    since=recent_update,
                    updated_at=recent_update,
                ).to_dict(),
                trigger_health.REPO_ALERTS_KEY: {"o/r": old_alert},
            }
        ),
        encoding="utf-8",
    )

    before = datetime.now(UTC).isoformat(timespec="seconds")
    assert trigger_health.record_failure("p", "l", "on_issue", "o/r", 401) is False
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw[trigger_health.REPO_ALERTS_KEY]["o/r"] >= before


def test_list_entries_exposes_degraded_project(monkeypatch):
    from fabrikant import cli

    monkeypatch.setattr(
        cli, "load_projects", lambda: {"p": {"repo": {"branch": "main"}, "loops": {}, "description": ""}}
    )
    trigger_health.record_failure("p", "l", "on_pr", "o/r", 403)

    entry = cli._list_entries()[0]

    assert entry["degraded"] is True
    assert entry["trigger_health"][0]["repo"] == "o/r"
    assert "degraded" in cli._degraded_note(entry["trigger_health"])


def test_cmd_list_text_shows_degraded_project(monkeypatch, capsys):
    """Text output must render an active outage instead of crashing on the serialized dicts."""
    from fabrikant import cli

    monkeypatch.setattr(
        cli, "load_projects", lambda: {"p": {"repo": {"branch": "main"}, "loops": {}, "description": ""}}
    )
    trigger_health.record_failure("p", "l", "on_issue", "o/r", 401)

    cli.cmd_list(None)

    out = capsys.readouterr().out
    assert "degraded" in out
    assert "on_issue o/r HTTP 401" in out
