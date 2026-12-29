"""Step: notify — _notify (alerts per spec) + _step_notify (step)."""

from __future__ import annotations

from pathlib import Path
from urllib import parse

import pytest

from fabrikant import gitops, secrets
from fabrikant.hosting import get_provider
from fabrikant.steps import notify
from fabrikant.steps.notify import ChannelResult


def _record(project: str = "p", loop: str = "l", status: str = "fail", rid: str = "r1") -> dict:
    return {"project": project, "loop": loop, "status": status, "id": rid, "trigger": "test"}


# ---------------------------------------------------------------- _notify
def test_notify_no_config() -> None:
    assert notify._notify({}, _record()) == []


def test_notify_event_not_configured() -> None:
    # status=fail → ev=run_failed, but events=run_passed → no fire
    spec = {"notify": {"events": ["run_passed"], "slack": "https://x"}}
    assert notify._notify(spec, _record(status="fail")) == []


def test_notify_no_matching_event() -> None:
    # status=pass → ev=run_passed, events=run_failed → no fire
    spec = {"notify": {"events": ["run_failed"], "slack": "https://x"}}
    assert notify._notify(spec, _record(status="pass")) == []


def test_notify_trigger_degraded_is_its_own_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR 0077: the outage alert is the dedicated `trigger_degraded` event — no
    synthetic run record (no fake run id), the repo and status ride in the payload,
    and `run_failed`-only subscribers receive nothing."""
    calls: list[dict] = []
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: calls.append(payload) or (200, "ok"))
    record = {
        "id": "",
        "project": "p",
        "loop": "l",
        "status": "fail",
        "trigger": "on_issue",
        "failure_kind": "environment",
        "error": "on_issue poll of o/r failed: HTTP 401 — credentials rejected",
        "repo": "o/r",
        "http_status": 401,
        "event": "trigger_degraded",
    }
    sent = notify._notify({"notify": {"webhooks": [{"name": "wh", "url": "https://x"}]}}, record)
    assert sent and sent[0].ok
    payload = calls[0]
    assert payload["event"] == "trigger_degraded"
    assert payload["lauf"] == "" and payload["repo"] == "o/r" and payload["http_status"] == 401
    # a subscriber that only wants run alerts does not see outages
    calls.clear()
    assert (
        notify._notify({"notify": {"events": ["run_failed"], "webhooks": [{"name": "wh", "url": "https://x"}]}}, record)
        == []
    )
    assert calls == []
    # explicitly unsubscribed: no fire either
    assert (
        notify._notify(
            {"notify": {"events": ["run_failed", "run_exhausted"], "webhooks": [{"name": "wh", "url": "https://x"}]}},
            record,
        )
        == []
    )


def test_notify_trigger_degraded_opens_github_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    record = {
        "id": "",
        "project": "p",
        "loop": "l",
        "status": "fail",
        "trigger": "on_pr",
        "repo": "o/r",
        "http_status": 403,
        "event": "trigger_degraded",
        "error": "credentials rejected",
    }
    opened: list[str] = []
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: (200, "ok"))
    monkeypatch.setattr(
        notify,
        "_alert_issue",
        lambda provider, repo, labels, rec, tail: (
            opened.append(rec["trigger"]) or ChannelResult("github-issue:201", ok=True)
        ),
    )
    notify._notify({"github": "o/r", "notify": {"github_issue": True}}, record)
    assert opened == ["on_pr"]


def test_notify_slack_and_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def _post(url: str, payload: dict) -> tuple[int, str]:
        calls.append(url)
        return (200, "ok")

    monkeypatch.setattr(notify, "_http_post", _post)
    spec = {
        "notify": {
            "events": ["run_failed"],
            "slack": "https://hooks.slack.com/x",
            "webhooks": [{"name": "dd", "url": "https://dd/x"}],
        }
    }
    sent = notify._notify(spec, _record(status="fail"))
    assert ChannelResult("slack:200", ok=True) in sent
    assert ChannelResult("dd:200", ok=True) in sent
    assert len(calls) == 2


def test_notify_slack_dict_form(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    def _post(url, payload):
        seen["url"] = url
        return (201, "ok")

    monkeypatch.setattr(notify, "_http_post", _post)
    spec = {"notify": {"events": ["run_failed"], "slack": {"url": "https://hooks/x"}}}
    sent = notify._notify(spec, _record(status="fail"))
    assert seen["url"] == "https://hooks/x"
    assert ChannelResult("slack:201", ok=True) in sent


def test_notify_github_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notify, "_http_post", lambda u, p: (200, "ok"))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", lambda m, u, t, payload=None, accept=None: {"number": 42})
    spec = {
        "notify": {"events": ["run_failed"], "github_issue": True, "issue_labels": ["fabrikant"]},
        "github": "o/r",
    }
    sent = notify._notify(spec, _record(status="error"))
    assert ChannelResult("issue#42", ok=True) in sent


def test_notify_github_issue_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notify, "_http_post", lambda u, p: (200, "ok"))
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")

    def _boom(m, u, t, payload=None, accept=None):
        raise RuntimeError("gh down")

    monkeypatch.setattr(gitops, "_gh_api", _boom)
    spec = {"notify": {"events": ["run_failed"], "github_issue": True}, "github": "o/r"}
    sent = notify._notify(spec, _record(status="fail"))
    assert any(r.label.startswith("issue:error") and not r.ok for r in sent)


def test_notify_github_issue_programming_error_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Programming errors in the alert-issue path (not API errors) propagate —
    they are NOT turned into a channel entry (otherwise real bugs would be
    swallowed as an apparently normal channel status)."""
    monkeypatch.setattr(notify, "_http_post", lambda u, p: (200, "ok"))

    def _bug(provider, gh: str, labels: list[str], record: dict, tail: str) -> str:
        raise TypeError("bug")

    monkeypatch.setattr(notify, "_alert_issue", _bug)
    spec = {"notify": {"events": ["run_failed"], "github_issue": True}, "github": "o/r"}
    with pytest.raises(TypeError, match="bug"):
        notify._notify(spec, _record(status="fail"))


def test_notify_github_issue_api_error_becomes_channel_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """API/token/network errors (per the _GH_API_ERRORS contract) still become
    a channel entry `issue:error(...)` — the run is not killed."""
    monkeypatch.setattr(notify, "_http_post", lambda u, p: (200, "ok"))

    def _api_err(provider, gh: str, labels: list[str], record: dict, tail: str) -> str:
        raise RuntimeError("gh down")

    monkeypatch.setattr(notify, "_alert_issue", _api_err)
    spec = {"notify": {"events": ["run_failed"], "github_issue": True}, "github": "o/r"}
    assert notify._notify(spec, _record(status="fail")) == [ChannelResult("issue:error(gh down)", ok=False)]


def test_notify_github_issue_no_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notify, "_http_post", lambda u, p: (200, "ok"))
    spec = {"notify": {"events": ["run_failed"], "github_issue": True}}  # no github
    sent = notify._notify(spec, _record(status="fail"))
    assert sent == []


def test_notify_log_tail(runs_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Log file exists → log_tail is filled
    d = runs_dir / "p"
    d.mkdir(parents=True, exist_ok=True)
    (d / "r1.log").write_text("line1\nline2\n")
    seen: dict = {}
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: seen.update(payload=payload) or (200, "ok"))
    # Webhook payload carries the full payload (incl. log_tail); Slack packs the
    # tail into the text.
    spec = {"notify": {"events": ["run_failed"], "webhooks": [{"name": "w", "url": "https://x"}]}}
    notify._notify(spec, _record(status="fail"))
    assert "line2" in seen["payload"]["log_tail"]


def test_notify_log_tail_redacted(runs_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """log_tail is redacted before sending (ADR 0026)."""
    d = runs_dir / "p"
    d.mkdir(parents=True, exist_ok=True)
    (d / "r1.log").write_text("password=supersecret\n")
    seen: dict = {}
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: seen.update(payload=payload) or (200, "ok"))
    spec = {"notify": {"events": ["run_failed"], "webhooks": [{"name": "w", "url": "https://x"}]}}
    notify._notify(spec, _record(status="fail"))
    assert "supersecret" not in seen["payload"]["log_tail"]
    assert "[REDACTED]" in seen["payload"]["log_tail"]


def test_notify_log_tail_redaction_disabled(runs_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ALERT_LOG_REDACTION=False → log_tail unchanged."""
    d = runs_dir / "p"
    d.mkdir(parents=True, exist_ok=True)
    (d / "r1.log").write_text("password=supersecret\n")
    seen: dict = {}
    monkeypatch.setattr(notify.config, "ALERT_LOG_REDACTION", False)
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: seen.update(payload=payload) or (200, "ok"))
    spec = {"notify": {"events": ["run_failed"], "webhooks": [{"name": "w", "url": "https://x"}]}}
    notify._notify(spec, _record(status="fail"))
    assert "supersecret" in seen["payload"]["log_tail"]


def test_notify_log_tail_pii_redacted(runs_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PII in the log tail (hostnames, paths) is redacted before sending — alert channels are
    public (issue: alert issues leaked local hostnames/deployment paths)."""
    d = runs_dir / "p"
    d.mkdir(parents=True, exist_ok=True)
    (d / "r1.log").write_text("egress failed: llama.duckdns.org:8080 unreachable\nworkdir /home/alice/llama\n")
    seen: dict = {}
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: seen.update(payload=payload) or (200, "ok"))
    spec = {"notify": {"events": ["run_failed"], "webhooks": [{"name": "w", "url": "https://x"}]}}
    notify._notify(spec, _record(status="fail"))
    tail = seen["payload"]["log_tail"]
    assert "duckdns.org" not in tail and "/home/alice" not in tail
    assert "[REDACTED]" in tail


def test_notify_log_tail_bare_token_redacted(runs_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A long base64/hex token without a known prefix that is not a registered secret value is
    still redacted: default-deny for token-like shapes (issue #321)."""
    token = "qkcegjzcfn83x2vd01lmwp9kruhbtsypzvdx"
    d = runs_dir / "p"
    d.mkdir(parents=True, exist_ok=True)
    (d / "r1.log").write_text(f"session payload {token} issued\n")
    seen: dict = {}
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: seen.update(payload=payload) or (200, "ok"))
    spec = {"notify": {"events": ["run_failed"], "webhooks": [{"name": "w", "url": "https://x"}]}}
    notify._notify(spec, _record(status="fail"))
    tail = seen["payload"]["log_tail"]
    assert token not in tail
    assert "[REDACTED]" in tail


def test_alert_issue_scrubs_pii_from_title_and_body(runs_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The alert-issue text (title: error text, body: log tail) is scrubbed of secrets and
    PII before posting; the dedup fingerprint stays unchanged (from the raw record)."""
    d = runs_dir / "fabrikant"
    d.mkdir(parents=True, exist_ok=True)
    (d / "r1.log").write_text("egress failed: llama.duckdns.org:8080 unreachable\n")
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)
    rec = _failed("r1", summary="egress to llama.duckdns.org failed from /data/serve")
    notify._notify(_gh_spec(), rec)
    (_, _, payload) = fake.posts("/issues")[0]
    assert payload is not None
    text = payload["title"] + payload["body"]
    assert "duckdns.org" not in text
    assert "/data/serve" not in text
    assert "[REDACTED]" in text
    assert f"fabrikant-alert:fp={notify._alert_fingerprint(rec)}" in payload["body"]


# ---------------------------------------------------------------- Alert-Dedup
_COPILOT_FAIL = "agent session failed: copilot: session ended without a final answer (session copilot-{sid})"


def _failed(rid: str, sid: str = "8a1f1b454c95", summary: str = _COPILOT_FAIL, step: str = "review") -> dict:
    rec = _record(project="fabrikant", loop="review-pr", status="fail", rid=rid)
    rec["steps"] = [
        {"name": "prepare", "status": "pass", "summary": "ok"},
        {"name": step, "status": "fail", "summary": summary.format(sid=sid)},
    ]
    return rec


class _FakeGitHub:
    """`_gh_api` double: holds open issues, records calls."""

    def __init__(self, open_issues: list[dict] | None = None, fail_lookup: bool = False) -> None:
        self.issues = list(open_issues or [])
        self.fail_lookup = fail_lookup
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, method: str, url: str, token: str, payload: dict | None = None) -> object:
        self.calls.append((method, url, payload))
        if method == "GET":
            if self.fail_lookup:
                raise RuntimeError("gh down")
            return [i for i in self.issues if i["state"] == "open"]
        if url.endswith("/comments"):
            return {"id": 1}
        num = 100 + len(self.issues)
        assert payload is not None
        self.issues.append({"number": num, "state": "open", "body": payload["body"]})
        return {"number": num}

    def posts(self, suffix: str) -> list[tuple[str, str, dict | None]]:
        return [c for c in self.calls if c[0] == "POST" and c[1].endswith(suffix)]


def _gh_spec() -> dict:
    return {
        "notify": {"events": ["run_failed"], "github_issue": True, "issue_labels": ["fabrikant-alert"]},
        "github": "o/r",
    }


def _patch_gh(monkeypatch: pytest.MonkeyPatch, fake: _FakeGitHub) -> None:
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", fake)


def test_alert_fingerprint_ignores_run_and_session_ids() -> None:
    a = notify._alert_fingerprint(_failed("20261019T103001Z-5cc6786ae679-review-pr", sid="8a1f1b454c95"))
    b = notify._alert_fingerprint(_failed("20261019T114000Z-e57f92914fe7-review-pr", sid="ee9f51d7ad6f"))
    assert a == b


def test_alert_fingerprint_differs_by_error_step_and_loop() -> None:
    base = notify._alert_fingerprint(_failed("r1"))
    assert notify._alert_fingerprint(_failed("r1", summary="agent timeout")) != base
    assert notify._alert_fingerprint(_failed("r1", step="lint")) != base
    other_loop = _failed("r1")
    other_loop["loop"] = "develop"
    assert notify._alert_fingerprint(other_loop) != base


def test_alert_fingerprint_keeps_meaningful_numbers() -> None:
    """Short numbers are meaningful (error count, port) → do not normalize."""
    a = notify._alert_fingerprint(_failed("r1", summary="1 error(s) in build"))
    b = notify._alert_fingerprint(_failed("r2", summary="2 error(s) in build"))
    assert a != b
    # Long hex tokens (IDs) are still normalized
    c = notify._alert_fingerprint(_failed("r1", summary="failed at 8a1f1b454c95"))
    d = notify._alert_fingerprint(_failed("r2", summary="failed at ee9f51d7ad6f"))
    assert c == d


def test_alert_fingerprint_keeps_long_decimal_numbers() -> None:
    """Long decimal numbers (timestamps, epoch ms) are not hex tokens →
    they stay (otherwise different errors would collapse together)."""
    a = notify._alert_fingerprint(_failed("r1", summary="timeout after 1729345678901 ms"))
    b = notify._alert_fingerprint(_failed("r2", summary="timeout after 1729345679000 ms"))
    assert a != b
    # Hex tokens with a-f are still normalized
    c = notify._alert_fingerprint(_failed("r1", summary="failed at 8a1f1b454c95"))
    d = notify._alert_fingerprint(_failed("r2", summary="failed at ee9f51d7ad6f"))
    assert c == d


def test_alert_fingerprint_normalizes_uuids() -> None:
    a = notify._alert_fingerprint(_failed("r1", summary="session 550e8400-e29b-41d4-a716-446655440000"))
    b = notify._alert_fingerprint(_failed("r2", summary="session 6ba7b810-9dad-41d4-80b4-00c04fd430c8"))
    assert a == b


def test_alert_fingerprint_stale_run_without_failed_step() -> None:
    """Stale run (dead man's switch): no failed step → run error."""
    rec = _record(status="error", rid="r1")
    rec["error"] = "stale: >6h in 'running' — Dead-Man's-Switch"
    rec2 = {**rec, "id": "r2"}
    assert notify._alert_fingerprint(rec) == notify._alert_fingerprint(rec2)
    assert notify._failure_reason(rec)[0] == "run"


def test_alert_redaction_failure_withholds_text_and_keeps_dedup(
    runs_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Redaction failure: original log tail and error text never reach any channel; the fixed
    withheld text is sent and a second failing run still comments on the open issue (ADR 0026)."""
    d = runs_dir / "fabrikant"
    d.mkdir(parents=True, exist_ok=True)
    (d / "r1.log").write_text("password=supersecret\n")
    (d / "r2.log").write_text("password=anothersecret\n")

    def _boom(text: str) -> str:
        raise ValueError(f"broken: {text}")

    monkeypatch.setattr(secrets, "redact_text", _boom)
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)
    posted: list[dict] = []
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: posted.append(payload) or (200, "ok"))
    spec = {
        **_gh_spec(),
        "notify": {
            **_gh_spec()["notify"],
            "webhooks": [{"name": "w", "url": "https://x"}],
        },
    }
    secret_summary = "failed with secret-alpha"
    with caplog.at_level("WARNING", logger="fabrikant.secrets"):
        first = notify._notify(spec, _failed("r1", summary=secret_summary))
        second = notify._notify(spec, _failed("r2", summary=secret_summary))
    assert first == [ChannelResult("w:200", ok=True), ChannelResult("issue#100", ok=True)]
    assert second == [ChannelResult("w:200", ok=True), ChannelResult("issue#100(+)", ok=True)]
    (_, _, issue_payload) = fake.posts("/issues")[0]
    assert issue_payload is not None
    issue_text = issue_payload["title"] + issue_payload["body"]
    for secret in ("supersecret", "secret-alpha"):
        assert secret not in issue_text
        assert secret not in posted[0]["log_tail"]
        assert secret not in caplog.text
    (_, _, comment_payload) = fake.posts("/issues/100/comments")[0]
    assert comment_payload is not None
    assert "anothersecret" not in comment_payload["body"]
    assert secrets.t("secrets.alert_text_withheld") in issue_text


def test_alert_dedup_comments_on_open_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (2026-10-19): 22 alert issues for the same error → now
    one issue, follow-up runs get a comment."""
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)
    first = notify._notify(_gh_spec(), _failed("run-a", sid="aaaaaaaaaaaa"))
    second = notify._notify(_gh_spec(), _failed("run-b", sid="bbbbbbbbbbbb"))
    assert first == [ChannelResult("issue#100", ok=True)]
    assert second == [ChannelResult("issue#100(+)", ok=True)]
    assert len(fake.posts("/issues")) == 1
    (comment,) = fake.posts("/issues/100/comments")
    assert comment[2] is not None
    assert "run-b" in comment[2]["body"]
    # Lookup filters open issues with the alert labels
    get_url = next(c[1] for c in fake.calls if c[0] == "GET")
    assert "state=open" in get_url
    assert "labels=fabrikant-alert" in get_url


def test_alert_new_issue_for_different_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)
    notify._notify(_gh_spec(), _failed("run-a"))
    sent = notify._notify(_gh_spec(), _failed("run-b", summary="agent timeout after 1800s"))
    assert sent == [ChannelResult("issue#101", ok=True)]
    assert len(fake.posts("/issues")) == 2


def test_alert_new_issue_after_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """A closed issue does not count — the error recurs → new issue."""
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)
    notify._notify(_gh_spec(), _failed("run-a"))
    fake.issues[0]["state"] = "closed"
    assert notify._notify(_gh_spec(), _failed("run-b")) == [ChannelResult("issue#101", ok=True)]


def test_alert_issue_body_carries_marker_and_title_without_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)
    rec = _failed("20261019T114000Z-e57f92914fe7-review-pr")
    notify._notify(_gh_spec(), rec)
    (_, _, payload) = fake.posts("/issues")[0]
    assert payload is not None
    assert f"fabrikant-alert:fp={notify._alert_fingerprint(rec)}" in payload["body"]
    assert payload["title"].startswith("[fabrikant] fabrikant/review-pr FAILED [unknown] — review:")
    assert rec["id"] not in payload["title"]
    assert payload["labels"] == ["fabrikant-alert"]


def test_alert_environment_title_bare_body_highlighted(monkeypatch: pytest.MonkeyPatch) -> None:
    """`environment`: the title carries the short value, the body the highlighted label (ADR 0035 no. 5)."""
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)
    rec = _failed("r-env")
    rec["failure_kind"] = "environment"
    notify._notify(_gh_spec(), rec)
    (_, _, payload) = fake.posts("/issues")[0]
    assert payload is not None
    assert payload["title"].startswith("[fabrikant] fabrikant/review-pr FAILED [environment] — review:")
    assert "braucht einen Menschen" not in payload["title"]
    assert "braucht einen Menschen" in payload["body"]


def test_alert_title_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    """Title: whitespace collapsed, markdown/brackets replaced, truncated."""
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)
    rec = _failed("r1", summary="line1\nline2 `code` [bracket] " + "x" * 120)
    notify._notify(_gh_spec(), rec)
    (_, _, payload) = fake.posts("/issues")[0]
    assert payload is not None
    title = payload["title"]
    prefix = "[fabrikant] fabrikant/review-pr FAILED [unknown] — review: "
    assert title.startswith(prefix)
    sanitized = title[len(prefix) :]
    assert "\n" not in title
    assert "`" not in sanitized and "[" not in sanitized and "]" not in sanitized
    assert len(sanitized) <= 80


def test_alert_lookup_failure_still_creates_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Broken lookup → rather a duplicate than a lost alert."""
    fake = _FakeGitHub(fail_lookup=True)
    _patch_gh(monkeypatch, fake)
    assert notify._notify(_gh_spec(), _failed("run-a")) == [ChannelResult("issue#100", ok=True)]


def test_alert_lookup_paginates_beyond_first_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """More open alert issues than one page → lookup keeps paginating
    (instead of overlooking the relevant issue on page 2+)."""
    monkeypatch.setattr(notify.config, "ALERT_OPEN_ISSUES_PAGE", 2)
    marker = notify._ALERT_MARKER.format(fp=notify._alert_fingerprint(_failed("run-a")))
    issues = [
        {"number": 1, "state": "open", "body": "different error pattern"},
        {"number": 2, "state": "open", "body": "also different"},
        {"number": 3, "state": "open", "body": f"something\n{marker}"},
    ]

    def _paged(method: str, url: str, token: str, payload: dict | None = None, accept=None) -> object:
        if method == "GET":
            qs = parse.parse_qs(parse.urlparse(url).query)
            page, per = int(qs["page"][0]), int(qs["per_page"][0])
            return issues[(page - 1) * per : page * per]
        return {"number": 100}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _paged)
    assert notify._find_open_alert(get_provider("o/r"), "o/r", ["fabrikant-alert"], marker) == 3


def test_alert_lookup_caps_page_size_to_github_max(monkeypatch: pytest.MonkeyPatch) -> None:
    """ALERT_OPEN_ISSUES_PAGE > GitHub limit → per_page is capped; otherwise
    a full 100 page would count as the "last" one and page 2 would never be read."""
    monkeypatch.setattr(notify.config, "ALERT_OPEN_ISSUES_PAGE", 500)
    monkeypatch.setattr(notify.config, "GH_MAX_PER_PAGE", 2)
    marker = notify._ALERT_MARKER.format(fp=notify._alert_fingerprint(_failed("run-a")))
    issues = [
        {"number": 1, "state": "open", "body": "different"},
        {"number": 2, "state": "open", "body": "different"},
        {"number": 3, "state": "open", "body": marker},
    ]

    def _capped(method: str, url: str, token: str, payload: dict | None = None, accept=None) -> object:
        qs = parse.parse_qs(parse.urlparse(url).query)
        page, per = int(qs["page"][0]), min(int(qs["per_page"][0]), 2)  # API cap like GitHub
        return issues[(page - 1) * per : page * per]

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _capped)
    assert notify._find_open_alert(get_provider("o/r"), "o/r", ["fabrikant-alert"], marker) == 3


def test_alert_lookup_aborts_after_max_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rate-limit protection: after ALERT_LOOKUP_MAX_PAGES pages the lookup is
    aborted (None → duplicate issue instead of burning the API budget)."""
    monkeypatch.setattr(notify.config, "ALERT_OPEN_ISSUES_PAGE", 2)
    monkeypatch.setattr(notify.config, "ALERT_LOOKUP_MAX_PAGES", 2)
    calls = 0

    def _infinite(method: str, url: str, token: str, payload: dict | None = None, accept=None) -> object:
        nonlocal calls
        if method == "GET":
            calls += 1
            return [{"number": calls * 10, "state": "open", "body": "no match"}] * 2
        return {"number": 100}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _infinite)
    assert notify._find_open_alert(get_provider("o/r"), "o/r", ["fabrikant-alert"], "marker") is None
    assert calls == 2


def test_alert_lookup_skips_pull_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """The GitHub issue list also contains PRs (field `pull_request`) → they are
    skipped; only real issues are checked for the marker."""
    marker = notify._ALERT_MARKER.format(fp=notify._alert_fingerprint(_failed("run-a")))
    issues = [
        {"number": 1, "state": "open", "body": f"PR body with {marker}", "pull_request": {"url": "x"}},
        {"number": 2, "state": "open", "body": f"Issue body with {marker}"},
    ]

    def _gh(method: str, url: str, token: str, payload: dict | None = None, accept=None) -> object:
        return issues

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _gh)
    assert notify._find_open_alert(get_provider("o/r"), "o/r", ["fabrikant-alert"], marker) == 2


def test_alert_fingerprint_normalizes_ids_to_named_token() -> None:
    """Normalized IDs are replaced by the named token (not '#')."""
    norm = notify._VOLATILE.sub(notify._VOLATILE_REPLACEMENT, "Error in 8a1f1b454c95 and 123e45678901")
    assert notify._VOLATILE_REPLACEMENT in norm
    assert "#" not in norm


def test_alert_fingerprint_is_16_hex_chars() -> None:
    """Fingerprint length 16 (64 bit) → collision risk negligible."""
    fp = notify._alert_fingerprint(_failed("r1"))
    assert len(fp) == 16
    assert all(c in "0123456789abcdef" for c in fp)


def test_alert_fingerprint_hex_token_vs_decimal_token() -> None:
    """Edge cases of the _VOLATILE regex: a hex token (at least one a-f, ≥ 8 chars)
    is normalized, a pure decimal number (even long) stays."""
    # Hex (with a-f) → both normalized → same fingerprint
    hex_a = notify._alert_fingerprint(_failed("r1", summary="id 8a1f1b454c95"))
    hex_b = notify._alert_fingerprint(_failed("r2", summary="id ee9f51d7ad6f"))
    assert hex_a == hex_b
    # Pure decimal number (no a-f) → stays → different
    dec_a = notify._alert_fingerprint(_failed("r1", summary="id 123456789012"))
    dec_b = notify._alert_fingerprint(_failed("r2", summary="id 123456789013"))
    assert dec_a != dec_b


def test_alert_fingerprint_embedded_id_in_longer_string() -> None:
    """Embedded IDs (e.g. `copilot-8a1f1b454c95`) are normalized,
    the surrounding text stays."""
    a = notify._alert_fingerprint(_failed("r1", summary="session copilot-8a1f1b454c95 ended"))
    b = notify._alert_fingerprint(_failed("r2", summary="session copilot-ee9f51d7ad6f ended"))
    assert a == b


def test_alert_fingerprint_no_over_eager_normalization() -> None:
    """No collapsing of different error patterns: short,
    meaningful numbers (ports, error counts) stay."""
    a = notify._alert_fingerprint(_failed("r1", summary="connect to port 8080 refused"))
    b = notify._alert_fingerprint(_failed("r2", summary="connect to port 8081 refused"))
    assert a != b


def test_alert_dedup_with_multiple_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    """Multiple issue_labels: lookup filters with all labels, dedup works."""
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)
    spec = _gh_spec()
    spec["notify"]["issue_labels"] = ["fabrikant-alert", "team-x"]
    first = notify._notify(spec, _failed("run-a"))
    second = notify._notify(spec, _failed("run-b", sid="bbbbbbbbbbbb"))
    assert first == [ChannelResult("issue#100", ok=True)]
    assert second == [ChannelResult("issue#100(+)", ok=True)]
    get_url = next(c[1] for c in fake.calls if c[0] == "GET")
    # each label quoted, joined by literal commas (a comma *inside* a label would be %2C)
    assert "labels=fabrikant-alert,team-x" in get_url
    (_, _, payload) = fake.posts("/issues")[0]
    assert payload is not None
    assert payload["labels"] == ["fabrikant-alert", "team-x"]


def test_alert_lookup_labels_with_special_chars_are_percent_encoded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Labels with special characters (spaces, +, #) → percent-encoded in the
    query; decoded, that yields the original value again (GitHub accepts
    percent-encoding — urlencode is safe here)."""
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)
    spec = _gh_spec()
    spec["notify"]["issue_labels"] = ["team x", "a+b", "c#d"]
    notify._notify(spec, _failed("run-a"))
    get_url = next(c[1] for c in fake.calls if c[0] == "GET")
    qs = parse.parse_qs(parse.urlparse(get_url).query)
    assert qs["labels"] == ["team x,a+b,c#d"]


def test_alert_post_without_number_reports_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """POST response without 'number' (shape change/error body) → clear error, no crash."""
    fake = _FakeGitHub()
    _patch_gh(monkeypatch, fake)

    def _gh_api_no_number(method: str, url: str, token: str, payload: dict | None = None, accept=None) -> object:
        if method == "GET":
            return []
        return {"message": "Validation Failed"}

    monkeypatch.setattr(gitops, "_gh_api", _gh_api_no_number)
    assert notify._notify(_gh_spec(), _failed("run-a")) == [
        ChannelResult("issue:error(keine Issue-Nummer in API-Antwort)", ok=False)
    ]


def test_alert_lookup_unexpected_shape_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unexpected API response (dict instead of list) → provider normalizes to an empty
    list → lookup returns None (no crash)."""

    def _dict_response(method: str, url: str, token: str, payload: dict | None = None, accept=None) -> object:
        return {"message": "rate limited"}

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _dict_response)
    assert notify._find_open_alert(get_provider("o/r"), "o/r", ["fabrikant-alert"], "marker") is None


def test_alert_lookup_skips_non_dict_elements(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unexpected non-dict list element (shape change) is skipped by the provider
    (no AttributeError); valid issues behind it are still checked."""
    marker = notify._ALERT_MARKER.format(fp=notify._alert_fingerprint(_failed("run-a")))
    issues = [
        "broken element",  # not a dict → skip
        {"number": 2, "state": "open", "body": f"Issue body with {marker}"},
    ]

    def _gh(method: str, url: str, token: str, payload: dict | None = None, accept=None) -> object:
        return issues

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _gh)
    assert notify._find_open_alert(get_provider("o/r"), "o/r", ["fabrikant-alert"], marker) == 2


def test_alert_comment_post_failure_reports_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Comment POST fails → clear channel entry, no crash."""
    fake = _FakeGitHub(open_issues=[{"number": 7, "state": "open", "body": "x"}])
    marker = notify._ALERT_MARKER.format(fp=notify._alert_fingerprint(_failed("run-a")))
    fake.issues[0]["body"] = marker

    def _gh_api(method: str, url: str, token: str, payload: dict | None = None, accept=None) -> object:
        if method == "GET":
            return fake.issues
        raise RuntimeError("gh down")

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _gh_api)
    assert notify._notify(_gh_spec(), _failed("run-a")) == [ChannelResult("issue:7(+):error(gh down)", ok=False)]


def test_alert_issue_create_post_failure_reports_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue-creation POST fails → clear channel entry, no crash."""

    def _gh_api(method: str, url: str, token: str, payload: dict | None = None, accept=None) -> object:
        if method == "GET":
            return []
        raise RuntimeError("gh down")

    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": "tok")
    monkeypatch.setattr(gitops, "_gh_api", _gh_api)
    assert notify._notify(_gh_spec(), _failed("run-a")) == [ChannelResult("issue:error(gh down)", ok=False)]


# ---------------------------------------------------------------- _step_notify
def _ctx() -> dict:
    return {"project": "p", "loop": "l", "run_id": "r1"}


def test_step_notify_no_channels() -> None:
    res = notify._step_notify(_ctx(), {"message": "hi"}, lambda m: None)
    assert res["ok"] is True
    assert "log only" in res["summary"]


def test_step_notify_slack(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: (200, "ok"))
    res = notify._step_notify(_ctx(), {"slack": "https://x", "message": "hi"}, lambda m: None)
    assert res["ok"] is True
    assert "200" in res["summary"]


def test_step_notify_webhook_fail_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: (500, "err"))
    res = notify._step_notify(_ctx(), {"webhooks": [{"name": "w", "url": "https://x"}]}, lambda m: None)
    assert res["ok"] is False
    assert "500" in res["summary"]


def test_step_notify_slack_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: seen.update(url=url) or (204, ""))
    res = notify._step_notify(_ctx(), {"slack": {"url": "https://dict"}}, lambda m: None)
    assert seen["url"] == "https://dict"
    assert res["ok"] is True


# ---------------------------------------------------------------- Retry chains (ADR 0036)
def _retry_spec(events: list[str]) -> dict:
    return {"notify": {"events": events, "webhooks": [{"name": "dd", "url": "https://dd/x"}]}}


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    payloads: list[dict] = []
    monkeypatch.setattr(notify, "_http_post", lambda url, payload: payloads.append(payload) or (200, "ok"))
    return payloads


@pytest.mark.parametrize("state", ["pending", "dismissed", "resolved"])
def test_notify_silent_while_chain_pending_or_dismissed(posted: list[dict], state: str) -> None:
    assert notify._notify(_retry_spec(["run_failed", "run_exhausted"]), _record(), retry_state=state) == []
    assert posted == []


def test_notify_exhausted_reaches_run_failed_subscribers(posted: list[dict]) -> None:
    """Whoever subscribed only to run_failed also gets the final failure."""
    sent = notify._notify(_retry_spec(["run_failed"]), _record(), retry_state="exhausted")
    assert sent == [ChannelResult("dd:200", ok=True)]
    assert posted[0]["event"] == "run_exhausted"


def test_notify_exhausted_only_subscription(posted: list[dict]) -> None:
    assert notify._notify(_retry_spec(["run_exhausted"]), _record(), retry_state="exhausted") == [
        ChannelResult("dd:200", ok=True)
    ]
    assert notify._notify(_retry_spec(["run_exhausted"]), _record()) == []  # run_failed not subscribed
