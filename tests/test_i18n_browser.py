"""Browser tests (Playwright/Chromium) for the UI language (ADR 0049, issue #370).

Loads the UI with a German or English browser language and checks:
- <html lang> follows the resolved language (localStorage > browser > "en")
- example texts are in the respective language
- the toggle in the header switches the language and persists it in
  localStorage; the stored choice wins over the browser language.
"""

from __future__ import annotations

import os
from contextlib import contextmanager

import pytest

from fabrikant import config

pytestmark = pytest.mark.browser

SPEC_YAML = """\
name: uitest
description: "i18n test project"
root: __ROOT__
repo:
  branch: main
loops:
  lint:
    description: "Lint loop"
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: "check", cmd: "echo lint"}
"""


@pytest.fixture
def fabrikant_home(tmp_path, monkeypatch):
    """Isolated FABRIKANT_HOME with a test spec (does not touch real data)."""
    home = tmp_path / "fabrikant_home"
    (home / "projects").mkdir(parents=True)
    (home / "runs" / "uitest").mkdir(parents=True)
    (home / "projects" / "uitest.fabrikant.yaml").write_text(SPEC_YAML.replace("__ROOT__", str(home)))
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    return home


@pytest.fixture
def fabrikant_url(fabrikant_home, live_server):
    """fabrikant HTTP server on a free port (without a scheduler)."""
    return live_server()


@pytest.fixture
def i18n_page(fabrikant_url):
    """Factory: Chromium page with a preset browser language (navigator.language)."""
    from playwright.sync_api import sync_playwright

    @contextmanager
    def open(browser_lang: str):
        with sync_playwright() as p:
            browser = p.chromium.launch()
            pg = browser.new_page(viewport={"width": 1280, "height": 560})
            pg.add_init_script(f"Object.defineProperty(navigator, 'language', {{value: '{browser_lang}'}});")
            pg.goto(fabrikant_url)
            pg.wait_for_selector("#projects .project")
            yield pg
            browser.close()

    yield open


def _wait_title(pg, text: str) -> None:
    """The start page says ``text`` once the open decisions are loaded."""
    pg.wait_for_function("(text) => document.querySelector('#startpage h1')?.textContent === text", arg=text)


def test_german_browser_gets_german_ui(i18n_page):
    """Browser language de → <html lang="de"> + German example texts."""
    with i18n_page("de-DE") as pg:
        pg.wait_for_function("document.documentElement.lang === 'de'")
        assert pg.get_attribute("html", "lang") == "de"
        _wait_title(pg, "Nichts wartet auf dich")
        assert pg.inner_text("#langtoggle") == "DE"
        assert pg.inner_text("#chattoggle") == "✉ Chat"
        assert pg.inner_text("#chatpanel .chatbar [data-i18n='chat.title']") == "fabrikant-copilot"


def test_english_browser_gets_english_ui(i18n_page):
    """Browser language en → <html lang="en"> + English example texts."""
    with i18n_page("en-US") as pg:
        pg.wait_for_function("document.documentElement.lang === 'en'")
        assert pg.get_attribute("html", "lang") == "en"
        _wait_title(pg, "Nothing is waiting for you")
        assert pg.inner_text("#langtoggle") == "EN"


def test_unknown_browser_language_falls_back_to_english(i18n_page):
    """Unknown browser language (e.g. fr) → 'en' fallback."""
    with i18n_page("fr-FR") as pg:
        pg.wait_for_function("document.documentElement.lang === 'en'")
        _wait_title(pg, "Nothing is waiting for you")


def test_toggle_switches_language_and_persists(i18n_page):
    """Toggle in the header: de → en, persists in localStorage, survives a reload."""
    with i18n_page("de-DE") as pg:
        pg.wait_for_function("document.documentElement.lang === 'de'")
        pg.click("#langtoggle")
        pg.wait_for_function("document.documentElement.lang === 'en'")
        _wait_title(pg, "Nothing is waiting for you")
        assert pg.inner_text("#langtoggle") == "EN"
        assert pg.evaluate("localStorage.getItem('fabrikant.lang')") == "en"
        # Second click back to de.
        pg.click("#langtoggle")
        pg.wait_for_function("document.documentElement.lang === 'de'")
        _wait_title(pg, "Nichts wartet auf dich")
        # Reload: the stored choice (de) wins over the browser language.
        pg.reload()
        pg.wait_for_function("document.documentElement.lang === 'de'")
        _wait_title(pg, "Nichts wartet auf dich")


def test_stored_choice_wins_over_browser_language(i18n_page):
    """Stored language choice (localStorage) wins over the browser language."""
    with i18n_page("de-DE") as pg:
        pg.wait_for_function("document.documentElement.lang === 'de'")
        pg.evaluate("localStorage.setItem('fabrikant.lang', 'en')")
        pg.reload()
        pg.wait_for_function("document.documentElement.lang === 'en'")
        _wait_title(pg, "Nothing is waiting for you")


def test_detail_view_renders_in_active_language(i18n_page):
    """Dynamic views (detail view) follow the active language."""
    with i18n_page("en-US") as pg:
        pg.wait_for_function("document.documentElement.lang === 'en'")
        pg.click("#projects .project")
        pg.wait_for_selector("#detail .loop")
        # Detail-view buttons in English.
        assert pg.locator("#detail button:has-text('graph')").count() >= 1
        assert pg.locator("#detail button:has-text('Setup')").count() == 1
        # Language switch → same view in German, buttons translated.
        pg.click("#langtoggle")
        pg.wait_for_function("document.documentElement.lang === 'de'")
        assert pg.locator("#detail .loop").count() >= 1
        # Toggle button shows "Graph" in list mode; the run button is translated.
        assert pg.locator("#detail button:has-text('Graph')").count() >= 1
        assert pg.locator("#detail button:has-text('starten')").count() >= 1


def test_llm_select_says_when_no_provider_is_configured(i18n_page, monkeypatch):
    """No LLM provider → disabled dropdown with a translated hint that follows the language switch."""
    for name in [n for n in os.environ if n.startswith("FABRIKANT_LLM")]:
        monkeypatch.delenv(name)
    option_text = "document.querySelector('#llmselect option')?.textContent === '{}'"
    with i18n_page("de-DE") as pg:
        pg.wait_for_function(option_text.format("kein Provider konfiguriert"))
        assert pg.is_disabled("#llmselect")
        pg.click("#langtoggle")
        pg.wait_for_function(option_text.format("no provider configured"))
