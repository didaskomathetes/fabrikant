"""Browser tests (Playwright/Chromium) for the chat's model dropdown (``#llmselect``).

The dropdown lists exactly what the chat can switch between: ``GET /api/llm``, i.e. env LLM providers plus
UI LLM connections (ADR 0052), without agent connections. The built-in opencode connection is listed but never
active by fallback: with no active provider a "choose a model" entry comes first. It is
filled as soon as the UI is usable (also right after a login), follows connection changes and, with
nothing selectable, says so and points to Settings.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager

import pytest

from fabrikant import auth, config, connections, llm

pytestmark = pytest.mark.browser

PASSWORD = "pw-llm-select-123"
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
    monkeypatch.setattr(llm, "_ACTIVE_FILE", home / "state" / "active_llm")
    llm.reset_cache()
    yield live_server()
    llm.reset_cache()


def _env_provider(monkeypatch, name="ollama", model="llama3.2:3b"):
    prefix = "FABRIKANT_LLM_" + name.upper().replace("-", "_")
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", name)
    monkeypatch.setenv(prefix + "_URL", "http://127.0.0.1:9/v1/chat/completions")
    monkeypatch.setenv(prefix + "_MODEL", model)


def _local_auth(monkeypatch, role=auth.ADMIN):
    monkeypatch.setenv("FABRIKANT_AUTH", "local")
    auth._sessions.clear()
    auth.add_user("ada", PASSWORD, role)


@pytest.fixture
def open_page(fabrikant_url):
    """Factory: a Chromium page on the UI (logged in when auth is ``local``), with the chat open unless
    ``open_chat=False``."""
    from playwright.sync_api import sync_playwright

    @contextmanager
    def _open(lang="en-US", login=False, open_chat=True):
        with sync_playwright() as p:
            browser = p.chromium.launch()
            pg = browser.new_page(viewport={"width": 1280, "height": 800})
            pg.add_init_script(f"Object.defineProperty(navigator, 'language', {{value: '{lang}'}});")
            pg.goto(fabrikant_url)
            if login:
                pg.wait_for_selector("#loginform:not(.hidden)")
                pg.fill("#login-user", "ada")
                pg.fill("#login-pass", PASSWORD)
                pg.click("#loginform button[type=submit]")
            pg.wait_for_selector("#projects .project")
            if open_chat:
                pg.click("#chattoggle")
            yield pg
            browser.close()

    return _open


def _is_llm_post(response) -> bool:
    """The answer to the dropdowns' ``POST /api/llm``. Wait on it instead of polling ``fetch`` inside
    ``page.wait_for_function``: that predicate does not await a returned Promise (truthy at once)."""
    return response.request.method == "POST" and response.url.endswith("/api/llm")


def _wait_options(pg, values):
    pg.wait_for_function(
        "want => JSON.stringify([...document.querySelectorAll('#llmselect option')].map(o => o.value)) === want",
        arg=json.dumps(values, separators=(",", ":")),
    )


def test_lists_env_provider_without_login(open_page, monkeypatch):
    monkeypatch.setenv("FABRIKANT_AUTH", "none")
    _env_provider(monkeypatch)
    with open_page() as pg:
        _wait_options(pg, ["ollama"])
        assert pg.is_enabled("#llmselect")
        assert pg.inner_text("#llmselect option") == "ollama · llama3.2:3b"
        assert pg.is_hidden("#llmhint")


def test_lists_env_provider_right_after_login(open_page, monkeypatch):
    """Regression: the dropdown was only filled at page load — with auth ``local`` the user was not signed in
    then, so it stayed empty until a connection was saved in Settings (the only other refresh).

    Checked while the chat is still closed: opening it refreshes the list too and would hide the bug."""
    _local_auth(monkeypatch, auth.VIEWER)
    _env_provider(monkeypatch)
    with open_page(login=True, open_chat=False) as pg:
        assert pg.is_hidden("#chatpanel")
        _wait_options(pg, ["ollama"])
        assert pg.eval_on_selector("#llmselect", "s => !s.disabled")
        assert pg.is_hidden("#chatpanel")


def test_logout_clears_the_dropdown(open_page, monkeypatch):
    """Signing out empties the dropdown: the next user at the login screen does not see the previous list."""
    _local_auth(monkeypatch)
    _env_provider(monkeypatch)
    with open_page(login=True) as pg:
        _wait_options(pg, ["ollama"])
        pg.click("#logout")
        pg.wait_for_selector("#loginform:not(.hidden)")
        _wait_options(pg, [])
        assert pg.eval_on_selector("#llmselect", "s => s.disabled")
        assert pg.is_hidden("#llmhint")


def test_only_the_latest_refresh_wins(open_page, monkeypatch):
    """Two overlapping refreshes (chat open + switching the model): the older, slower answer arrives last and
    must not overwrite the newer one."""
    monkeypatch.setenv("FABRIKANT_AUTH", "none")
    _env_provider(monkeypatch)
    with open_page() as pg:
        _wait_options(pg, ["ollama"])
        pg.evaluate(
            """() => {
              const real = window.fetch;
              let calls = 0;
              const answer = (name) => new Response(JSON.stringify(
                {providers: [{name, model: "m"}], active: name}), {headers: {"Content-Type": "application/json"}});
              window.fetch = (path, opts) => {
                if (path !== "/api/llm") return real(path, opts);
                calls += 1;
                return calls === 1
                  ? new Promise((resolve) => setTimeout(() => resolve(answer("old")), 400))
                  : Promise.resolve(answer("new"));
              };
              refreshLlm();
              return refreshLlm();
            }"""
        )
        _wait_options(pg, ["new"])
        pg.wait_for_timeout(800)  # the delayed, older answer has arrived by now
        assert pg.eval_on_selector_all("#llmselect option", "os => os.map(o => o.value)") == ["new"]


def test_preselects_default_ui_connection_and_skips_what_the_chat_cannot_use(open_page, monkeypatch):
    """The env agent backend is no chat model: not listed. The built-in opencode connection is listed."""
    monkeypatch.setenv("FABRIKANT_AUTH", "none")
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "opencode")
    _env_provider(monkeypatch)
    LLM = connections.ConnectionKind.LLM
    connections.save_connection(
        connections.Connection("opencode", LLM, driver=connections.DRIVER_OPENCODE, model="free-model")
    )
    connections.save_connection(
        connections.Connection(
            "hetzner", LLM, driver="http", endpoint="http://127.0.0.1:9/v1", model="qwen", is_default=True
        )
    )
    with open_page() as pg:
        _wait_options(pg, ["ollama", "hetzner", "opencode"])
        assert pg.eval_on_selector("#llmselect", "s => s.value") == "hetzner"


def test_builtin_opencode_alone_is_listed_but_must_be_chosen(open_page, monkeypatch):
    """Only the built-in opencode connection: not active by fallback, so the dropdown asks for a choice
    instead of showing a provider the chat would not use; choosing it makes it active."""
    monkeypatch.setenv("FABRIKANT_AUTH", "none")
    connections.save_connection(
        connections.Connection(
            "opencode", connections.ConnectionKind.LLM, driver=connections.DRIVER_OPENCODE, model="free-model"
        )
    )
    with open_page() as pg:
        _wait_options(pg, ["", "opencode"])
        assert pg.eval_on_selector("#llmselect", "s => s.value") == ""
        assert pg.is_enabled("#llmselect") and pg.is_hidden("#llmhint")
        pg.select_option("#llmselect", "opencode")
        _wait_options(pg, ["opencode"])
        assert pg.eval_on_selector("#llmselect", "s => s.value") == "opencode"


def test_model_picker_sets_the_persisted_provider_and_model(open_page, monkeypatch):
    """ADR 0052 amendment: a provider whose connection carries a models list gets a model picker next
    to the provider dropdown; picking a model sets the one persisted active choice (provider + model),
    and the picker reflects it after a reload. Without a models list there is no picker."""
    monkeypatch.setenv("FABRIKANT_AUTH", "none")
    connections.save_connection(
        connections.Connection(
            "multi",
            connections.ConnectionKind.LLM,
            driver="http",
            endpoint="http://127.0.0.1:9/v1",
            model="small",
            models=(connections.ModelSpec(id="small"), connections.ModelSpec(id="big")),
            is_default=True,
        )
    )
    with open_page() as pg:
        _wait_options(pg, ["multi"])
        pg.wait_for_selector("#llmmodelselect:not(.hidden)")
        assert pg.eval_on_selector_all("#llmmodelselect option", "os => os.map(o => o.value)") == ["small", "big"]
        assert pg.eval_on_selector("#llmmodelselect", "s => s.value") == "small"  # the provider default model
        with pg.expect_response(_is_llm_post):
            pg.select_option("#llmmodelselect", "big")
        # One persisted active choice: provider AND model (same process, so the module state shows it).
        assert llm.active_name() == "multi" and llm.active_model() == "big"
        assert llm.active_chat_provider()["model"] == "big"  # the chat/completions use the picked model
        pg.reload()
        pg.wait_for_selector("#projects .project")
        pg.click("#chattoggle")
        pg.wait_for_selector("#llmmodelselect:not(.hidden)")
        assert pg.eval_on_selector("#llmmodelselect", "s => s.value") == "big"  # survives a reload

    # A provider without a models list shows no picker (single-model connections stay as before).
    _env_provider(monkeypatch, name="solo")
    with open_page() as pg:
        _wait_options(pg, ["solo", "multi"])
        pg.wait_for_selector("#llmmodelselect:not(.hidden)")  # `multi` (with a list) is still active
        with pg.expect_response(_is_llm_post):
            pg.select_option("#llmselect", "solo")
        assert llm.active_name() == "solo"
        pg.wait_for_selector("#llmmodelselect.hidden", state="attached")  # the refresh after the switch hides it
        assert pg.is_hidden("#llmmodelselect")


def test_without_chat_provider_points_to_settings(open_page, monkeypatch):
    """Only an agent backend in env (no FABRIKANT_LLM_*): a disabled placeholder plus a hint that opens
    Settings — also after a login and a language switch."""
    _local_auth(monkeypatch)
    monkeypatch.setenv("FABRIKANT_AGENT_BACKEND", "opencode")
    with open_page(login=True) as pg:
        pg.wait_for_function("document.querySelector('#llmselect option')?.textContent === 'no provider configured'")
        assert pg.is_disabled("#llmselect")
        pg.wait_for_selector("#llmhint:visible")
        pg.click("#langtoggle")
        pg.wait_for_function(
            "document.querySelector('#llmselect option')?.textContent === 'kein Provider konfiguriert'"
        )
        assert "Einstellungen" in pg.get_attribute("#llmhint", "title")
        pg.click("#llmhint")
        pg.wait_for_selector("#settingspanel:not(.hidden)")


def test_no_settings_hint_for_who_cannot_add_connections(open_page, monkeypatch):
    """Connections are admin-only: a viewer without a chat provider gets the placeholder but no Settings hint."""
    _local_auth(monkeypatch, auth.VIEWER)
    with open_page(login=True) as pg:
        pg.wait_for_function("document.querySelector('#llmselect option')?.textContent === 'no provider configured'")
        assert pg.is_disabled("#llmselect")
        assert pg.is_hidden("#llmhint")


def test_follows_connection_changes(open_page, monkeypatch):
    """Saving or deleting an LLM connection in Settings updates the dropdown; reopening the chat picks up
    changes made elsewhere (another admin, the API)."""
    _local_auth(monkeypatch)
    with open_page(login=True) as pg:
        pg.wait_for_selector("#llmhint:visible")
        pg.click("#settingstoggle")
        pg.wait_for_selector("text=no connections yet")
        pg.click("#connadd")
        pg.fill("#cf-name", "local-llm")
        pg.select_option("#cf-kind", "llm")
        pg.select_option("#cf-driver", "http")
        pg.fill("#cf-endpoint", "http://127.0.0.1:9/v1/chat/completions")
        pg.click("#cf-modeladd")  # LLM connections set the model via the list editor
        pg.fill("#cf-modelslist .connmodelrow:nth-child(1) .cm-id", "qwen")
        pg.click("#connform button[type=submit]")
        _wait_options(pg, ["local-llm"])
        assert pg.is_enabled("#llmselect") and pg.is_hidden("#llmhint")
        pg.keyboard.press("Escape")

        connections.save_connection(
            connections.Connection(
                "other", connections.ConnectionKind.LLM, driver="http", endpoint="http://127.0.0.1:9/v1", model="m"
            )
        )
        pg.click("#chatclose")
        pg.click("#chattoggle")
        _wait_options(pg, ["local-llm", "other"])

        pg.click("#settingstoggle")
        pg.wait_for_selector("[data-conn-del=local-llm]")
        pg.once("dialog", lambda d: d.accept())
        pg.click("[data-conn-del=local-llm]")
        _wait_options(pg, ["other"])
