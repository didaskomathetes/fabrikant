"""Browser tests for the UI's recovery from a stale CSRF token (issue #1127, ADR 0030/0049).

A write that gets a 403 for an invalid CSRF token refreshes ``/api/session`` and retries once when the
session still belongs to the same user. A different/signed-out user, an unreadable session or a second
CSRF rejection shows the translated reload message instead of the raw 403. Other 403s and GETs are
unchanged.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager

import pytest

from fabrikant import auth, config

pytestmark = pytest.mark.browser

PASSWORD = "pw-csrf-recovery-123"
STATE_URL = "/api/projects/uitest/state"
STATE_BODY = json.dumps({"state": "paused", "loop": "lint"})
SPEC_YAML = """\
name: uitest
root: __ROOT__
repo:
  branch: main
loops:
  lint:
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: "check", cmd: "echo lint"}
"""


@pytest.fixture
def fabrikant_url(tmp_path, monkeypatch, live_server):
    home = tmp_path / "fabrikant_home"
    (home / "projects").mkdir(parents=True)
    (home / "runs" / "uitest").mkdir(parents=True)
    (home / "projects" / "uitest.fabrikant.yaml").write_text(SPEC_YAML.replace("__ROOT__", str(home)))
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    for name in [n for n in os.environ if n.startswith(("FABRIKANT_LLM", "FABRIKANT_AGENT_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    auth._sessions.clear()
    auth.add_user("ada", PASSWORD, auth.OPERATOR)
    auth.add_user("bob", PASSWORD, auth.OPERATOR)
    yield live_server()
    auth._sessions.clear()


@pytest.fixture
def open_page(fabrikant_url):
    """Factory: a Chromium page signed in as ada, with the UI ready."""
    from playwright.sync_api import sync_playwright

    @contextmanager
    def _open(lang="en-US"):
        with sync_playwright() as p:
            browser = p.chromium.launch()
            pg = browser.new_page(viewport={"width": 1280, "height": 800})
            pg.add_init_script(f"Object.defineProperty(navigator, 'language', {{value: '{lang}'}});")
            pg.goto(fabrikant_url)
            pg.wait_for_selector("#loginform:not(.hidden)")
            pg.fill("#login-user", "ada")
            pg.fill("#login-pass", PASSWORD)
            pg.click("#loginform button[type=submit]")
            pg.wait_for_selector("#projects .project")
            yield pg
            browser.close()

    return _open


def _post_state(pg):
    """Call the shared api() helper for a write and return ``{ok, value, error}``."""
    return pg.evaluate(
        """async ({url, body}) => {
          try {
            return {ok: true, value: await api(url, {
              method: "POST", headers: {"Content-Type": "application/json"}, body,
            })};
          } catch (e) {
            return {ok: false, error: e.message, detail: e.detail, status: e.status};
          }
        }""",
        {"url": STATE_URL, "body": STATE_BODY},
    )


def _track_writes(pg, suffix=STATE_URL):
    writes: list[str] = []

    def on_request(req):
        if req.method == "POST" and req.url.endswith(suffix):
            writes.append(req.headers.get("x-csrf-token", ""))

    pg.on("request", on_request)
    return writes


def test_same_user_new_csrf_retries_once_and_succeeds(open_page):
    """Re-login in another tab (same user, new cookie/token): write succeeds after exactly one retry."""
    with open_page() as pg:
        old_csrf = pg.evaluate("auth.csrf")
        pg.evaluate(
            """async (pw) => {
              await fetch('/api/login', {method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({user: 'ada', password: pw})});
            }""",
            PASSWORD,
        )
        new_csrf = pg.evaluate("auth.csrf")  # cached token is still the old one
        assert new_csrf == old_csrf
        writes = _track_writes(pg)
        res = _post_state(pg)
        assert res["ok"], res
        assert len(writes) == 2
        assert writes[0] == old_csrf and writes[1] != old_csrf
        assert pg.evaluate("auth.csrf") == writes[1]
        assert pg.evaluate("auth.user") == "ada"


@pytest.mark.parametrize("lang", ["en-US", "de-DE"])
def test_different_user_shows_translated_reload_message_without_retry(open_page, lang):
    """Another user's session: no retry, translated reload message instead of the raw 403."""
    with open_page(lang) as pg:
        pg.wait_for_function(f"document.documentElement.lang === '{lang[:2]}'")
        pg.evaluate(
            """async (pw) => {
              await fetch('/api/login', {method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({user: 'bob', password: pw})});
            }""",
            PASSWORD,
        )
        writes = _track_writes(pg)
        res = _post_state(pg)
        assert not res["ok"]
        assert len(writes) == 1
        expected = pg.evaluate("t('session.changedReload')")
        assert res["error"] == expected and res["detail"] == expected
        assert "403" not in res["error"] and "csrf" not in res["error"].lower()
        assert pg.evaluate("auth.user") == "bob"


def test_concurrent_writes_after_user_change_do_not_retry(open_page):
    """Two writes in flight from ada when the cookie moved to bob: neither retries as bob."""
    with open_page() as pg:
        pg.evaluate(
            """async (pw) => {
              await fetch('/api/login', {method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({user: 'bob', password: pw})});
            }""",
            PASSWORD,
        )
        writes = _track_writes(pg)
        results = pg.evaluate(
            """async ({url, body}) => {
              const realFetch = window.fetch;
              let posts = 0;
              window.fetch = async (path, opts) => {
                const res = await realFetch(path, opts);
                const method = ((opts && opts.method) || "GET").toUpperCase();
                if (method === "POST" && String(path) === url) {
                  posts += 1;
                  if (posts === 2) {
                    // Hold the second 403 until the first write refreshed auth.user to bob.
                    const deadline = Date.now() + 2000;
                    while (auth.user !== "bob" && Date.now() < deadline) {
                      await new Promise((r) => setTimeout(r, 5));
                    }
                  }
                }
                return res;
              };
              const write = async () => {
                try {
                  await api(url, {
                    method: "POST",
                    headers: {"Content-Type": "application/json"},
                    body,
                  });
                  return {ok: true};
                } catch (e) {
                  return {ok: false, error: e.message, detail: e.detail, status: e.status};
                }
              };
              return Promise.all([write(), write()]);
            }""",
            {"url": STATE_URL, "body": STATE_BODY},
        )
        assert len(writes) == 2
        expected = pg.evaluate("t('session.changedReload')")
        for res in results:
            assert not res["ok"]
            assert res["error"] == expected and res["detail"] == expected
            assert "403" not in res["error"] and "csrf" not in res["error"].lower()
        assert pg.evaluate("auth.user") == "bob"


def test_signed_out_session_shows_reload_message_without_retry(open_page):
    """The refreshed session belongs to no user: reload message, no retry."""
    with open_page() as pg:
        old_csrf = pg.evaluate("auth.csrf")
        calls = {"post": 0}

        def handle_post(route):
            calls["post"] += 1
            route.fulfill(
                status=403,
                content_type="application/json",
                body=json.dumps({"error": "invalid CSRF token"}),
            )

        def handle_session(route):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"mode": "local", "user": None, "role": None, "csrf": None}),
            )

        pg.route(f"**{STATE_URL}", handle_post)
        pg.route("**/api/session", handle_session)
        res = _post_state(pg)
        assert not res["ok"]
        assert calls["post"] == 1
        assert res["error"] == pg.evaluate("t('session.changedReload')")
        assert pg.evaluate("auth.user") is None
        assert old_csrf


def test_second_csrf_rejection_shows_reload_message(open_page):
    """The retry again gets a CSRF 403: reload message, no loop (exactly two POSTs)."""
    with open_page() as pg:
        calls = {"post": 0, "session": 0}

        def handle_post(route):
            calls["post"] += 1
            route.fulfill(
                status=403,
                content_type="application/json",
                body=json.dumps({"error": "CSRF-Token ungültig"}),
            )

        def handle_session(route):
            calls["session"] += 1
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"mode": "local", "user": "ada", "role": "operator", "csrf": "fresh-token"}),
            )

        pg.route(f"**{STATE_URL}", handle_post)
        pg.route("**/api/session", handle_session)
        res = _post_state(pg)
        assert not res["ok"]
        assert calls == {"post": 2, "session": 1}
        assert res["error"] == pg.evaluate("t('session.changedReload')")
        assert pg.evaluate("auth.csrf") == "fresh-token"


def test_session_status_unreadable_shows_reload_message(open_page):
    """Fetching /api/session fails: reload message, no retry."""
    with open_page() as pg:
        calls = {"post": 0}

        def handle_post(route):
            calls["post"] += 1
            route.fulfill(
                status=403,
                content_type="application/json",
                body=json.dumps({"error": "invalid CSRF token"}),
            )

        pg.route(f"**{STATE_URL}", handle_post)
        pg.route("**/api/session", lambda route: route.abort())
        res = _post_state(pg)
        assert not res["ok"]
        assert calls["post"] == 1
        assert res["error"] == pg.evaluate("t('session.changedReload')")


def test_other_403_is_not_retried(open_page):
    """A 403 for another reason keeps its current handling (raw error, no session refresh)."""
    with open_page() as pg:
        calls = {"post": 0, "session": 0}

        def handle_post(route):
            calls["post"] += 1
            route.fulfill(
                status=403,
                content_type="application/json",
                body=json.dumps({"error": "role 'admin' required"}),
            )

        def handle_session(route):
            calls["session"] += 1
            route.continue_()

        pg.route(f"**{STATE_URL}", handle_post)
        pg.route("**/api/session", handle_session)
        res = _post_state(pg)
        assert not res["ok"]
        assert calls == {"post": 1, "session": 0}
        assert res["status"] == 403
        assert "role 'admin' required" in res["error"]


def test_failed_get_is_not_retried(open_page):
    """A GET answered with 403 behaves as before: no retry, raw error."""
    with open_page() as pg:
        calls = {"get": 0, "session": 0}

        def handle_get(route):
            calls["get"] += 1
            route.fulfill(
                status=403,
                content_type="application/json",
                body=json.dumps({"error": "invalid CSRF token"}),
            )

        def handle_session(route):
            calls["session"] += 1
            route.continue_()

        pg.route("**/api/runs**", handle_get)
        pg.route("**/api/session", handle_session)
        res = pg.evaluate(
            """async () => {
              try { await api('/api/runs'); return {ok: true}; }
              catch (e) { return {ok: false, error: e.message, status: e.status}; }
            }"""
        )
        assert not res["ok"]
        assert calls == {"get": 1, "session": 0}
        assert res["status"] == 403 and "invalid CSRF token" in res["error"]
