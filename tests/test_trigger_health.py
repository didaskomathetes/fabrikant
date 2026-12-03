"""Trigger health: rejected credentials degrade the project, alert once, recover on success."""

import fabrikant
from fabrikant import trigger_health
from fabrikant.hosting import HostingAuthError
from fabrikant.steps import notify


def _auth_error(status: int) -> HostingAuthError:
    return HostingAuthError(status, f"HTTP {status}")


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


def test_raw_http_401_from_a_provider_degrades(monkeypatch):
    """A provider that leaks the raw HTTP error instead of HostingAuthError still degrades."""
    import urllib.error
    from email.message import Message

    raw = urllib.error.HTTPError("https://api.github.com/repos/o/r/issues", 401, "Unauthorized", Message(), None)
    _check(monkeypatch, _FakeProvider(raw))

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


def test_401_degrades_once_and_logs_trigger_repo_status(monkeypatch, capsys):
    provider = _FakeProvider(_auth_error(401))
    _check(monkeypatch, provider)

    degraded = trigger_health.entries("p")
    assert len(degraded) == 1
    outage = degraded[0]
    assert (outage.trigger, outage.repo, outage.status) == ("on_issue", "o/r", 401)
    assert trigger_health.is_degraded("p")

    out = capsys.readouterr().out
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
