"""Browser test (Playwright/Chromium) for the "Connections" settings menu (ADR 0052)."""

from __future__ import annotations

import pytest

from fabrikant import config, connections

pytestmark = pytest.mark.browser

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
    monkeypatch.setattr(config, "STATE_DIR", home / "state")
    return live_server()


@pytest.fixture
def page(fabrikant_url):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 800})
        pg.add_init_script("Object.defineProperty(navigator, 'language', {value: 'en-US'});")
        pg.goto(fabrikant_url)
        pg.wait_for_selector("#projects .project")
        yield pg
        browser.close()


def test_add_edit_delete_connection_via_settings(page):
    page.click("#settingstoggle")
    page.wait_for_selector("#settingspanel:not(.hidden)")
    page.wait_for_selector("text=no connections yet")  # list is loaded asynchronously

    page.click("#connadd")
    page.fill("#cf-name", "oc")
    page.select_option("#cf-driver", "opencode")
    page.fill("#cf-endpoint", "http://127.0.0.1:4096")
    page.fill("#cf-model", "llama/q")
    page.fill("#cf-secret", "pw-secret-123")
    page.check("#cf-default")
    page.click("#connform button[type=submit]")
    page.wait_for_selector("#settingsbody td:text-is('oc')")
    row = page.inner_text("#settingsbody tbody tr")
    assert "opencode" in row and "default" in row and "🔑" in row
    assert "pw-secret-123" not in page.content()
    assert connections.get_connection("oc", connections.ConnectionKind.AGENT).secret == "pw-secret-123"

    page.click("[data-conn-edit=oc]")
    assert page.get_attribute("#cf-secret", "placeholder").startswith("set")
    page.fill("#cf-model", "llama/other")
    page.click("#connform button[type=submit]")
    page.wait_for_selector("#settingsbody td:text-is('http://127.0.0.1:4096 · llama/other')")
    assert connections.get_connection("oc", connections.ConnectionKind.AGENT).secret == "pw-secret-123"

    page.once("dialog", lambda d: d.accept())
    page.click("[data-conn-del=oc]")
    page.wait_for_selector("text=no connections yet")


def test_invalid_connection_shows_server_error(page):
    page.click("#settingstoggle")
    page.click("#connadd")
    page.fill("#cf-name", "bad name")
    page.click("#connform button[type=submit]")
    page.wait_for_function("document.querySelector('#cf-error').textContent.length > 0")
    assert "Name" in page.inner_text("#cf-error")


def test_escape_closes_settings(page):
    page.click("#settingstoggle")
    page.keyboard.press("Escape")
    assert "hidden" in page.get_attribute("#settingspanel", "class")


def test_short_secret_shows_masking_hint(page):
    """Secrets below the masking threshold (secrets.MIN_SECRET_LEN) get a hint while typing."""
    page.click("#settingstoggle")
    page.wait_for_selector("#settingspanel:not(.hidden)")
    page.wait_for_selector("text=no connections yet")
    page.click("#connadd")
    page.fill("#cf-secret", "short")
    assert "not masked in logs" in page.inner_text("#cf-secret-hint")
    page.fill("#cf-secret", "long-enough-secret")
    assert page.inner_text("#cf-secret-hint") == ""


def test_connection_form_hints(page):
    """Name rule for new connections; the endpoint hint only for the HTTP LLM driver."""
    page.click("#settingstoggle")
    page.wait_for_selector("text=no connections yet")
    page.click("#connadd")
    assert "no spaces" in page.inner_text("#cf-name-hint")
    assert page.is_hidden("#cf-endpoint-hint")  # agent backend
    page.select_option("#cf-kind", "llm")
    page.select_option("#cf-driver", "http")
    assert "/v1/chat/completions" in page.inner_text("#cf-endpoint-hint")
    assert page.get_attribute("#cf-endpoint", "placeholder").endswith("/v1/chat/completions")
    other = page.eval_on_selector("#cf-driver", "s => [...s.options].map(o => o.value).find(v => v !== 'http')")
    page.select_option("#cf-driver", other)
    assert page.is_hidden("#cf-endpoint-hint")
    assert page.get_attribute("#cf-endpoint", "placeholder") == ""


def test_claude_code_connection_form_shows_auth_mode_only_for_claude_code(page):
    page.click("#settingstoggle")
    page.wait_for_selector("text=no connections yet")
    page.click("#connadd")
    page.select_option("#cf-driver", "opencode")
    assert page.is_hidden("#cf-auth-mode-row")
    assert page.is_hidden("#cf-auth-mode")
    page.select_option("#cf-driver", "claude_code")
    assert page.is_visible("#cf-auth-mode-row")
    assert page.is_visible("#cf-auth-mode")
    assert page.inner_text("label[for=cf-auth-mode]") == "Authentication mode"
    assert page.eval_on_selector("#cf-auth-mode", "s => [...s.options].map(o => o.value)") == [
        "",
        "api_key",
        "subscription",
    ]
    # A secret without a mode is refused by the server; the form shows the auth_mode error and saves nothing.
    page.fill("#cf-name", "claude-sub")
    page.fill("#cf-model", "sonnet")
    page.fill("#cf-secret", "sk-ant-oat01-browser")
    page.click("#connform button[type=submit]")
    page.wait_for_function("document.querySelector('#cf-error').textContent.includes('auth_mode')")
    assert "sk-ant-oat01-browser" not in page.content()
    assert connections.get_connection("claude-sub", connections.ConnectionKind.AGENT) is None

    page.select_option("#cf-auth-mode", "subscription")
    page.click("#connform button[type=submit]")
    page.wait_for_selector("#connform", state="detached")
    page.wait_for_selector("[data-conn-edit=claude-sub]")
    saved = connections.get_connection("claude-sub", connections.ConnectionKind.AGENT)
    assert saved is not None and saved.auth_mode == "subscription"
    assert saved.secret == "sk-ant-oat01-browser"

    # Editing shows the stored mode; switching to an LLM connection hides the selector again.
    page.click("[data-conn-edit=claude-sub]")
    assert page.is_visible("#cf-auth-mode")
    assert page.input_value("#cf-auth-mode") == "subscription"
    page.select_option("#cf-kind", "llm")
    assert page.is_hidden("#cf-auth-mode-row")
    page.select_option("#cf-driver", "http")
    assert page.is_hidden("#cf-auth-mode-row")


def test_llm_connection_form_edits_the_model_list(page):
    """ADR 0052 amendment: LLM connections edit the models list as rows (id + default radio +
    remove); the checked row (else the first) is the saved default model, and the form has no
    free-text model field for LLM connections (agent connections keep it)."""
    page.click("#settingstoggle")
    page.wait_for_selector("text=no connections yet")
    page.click("#connadd")
    assert page.is_hidden("#cf-models-row")  # agent connection: no model list
    page.fill("#cf-name", "multi")
    page.select_option("#cf-kind", "llm")
    page.select_option("#cf-driver", "http")
    page.fill("#cf-endpoint", "http://127.0.0.1:9/v1/chat/completions")
    assert page.is_hidden("#cf-model")  # LLM connection: the list editor replaces the free-text field
    assert page.is_visible("#cf-models-row")
    page.click("#cf-modeladd")
    page.fill("#cf-modelslist .connmodelrow:nth-child(1) .cm-id", "small")
    # The first row becomes the default at once (the radio shows what saving stores) and is
    # named after its id field, so a screen reader can tell the rows apart.
    assert page.get_by_role("radio", name="default small").is_checked()
    page.click("#cf-modeladd")
    page.fill("#cf-modelslist .connmodelrow:nth-child(2) .cm-id", "big")
    page.check("#cf-modelslist .connmodelrow:nth-child(2) input[type=radio]")
    page.click("#connform button[type=submit]")
    page.wait_for_selector("#connform", state="detached")  # the list reloads and closes the form
    saved = connections.get_connection("multi", connections.ConnectionKind.LLM)
    assert [m.id for m in saved.models] == ["small", "big"]
    assert saved.model == "big"  # the checked row is the default model

    page.click("[data-conn-edit=multi]")
    ids = page.eval_on_selector_all("#cf-modelslist .cm-id", "els => els.map(e => e.value)")
    assert ids == ["small", "big"]
    assert page.is_checked("#cf-modelslist .connmodelrow:nth-child(2) input[type=radio]")
    # Removing the default row hands the radio to the first remaining row.
    page.get_by_role("button", name="Remove model big").click()
    assert page.is_checked("#cf-modelslist .connmodelrow:nth-child(1) input[type=radio]")
    page.click("#connform button[type=submit]")
    page.wait_for_selector("#connform", state="detached")
    saved = connections.get_connection("multi", connections.ConnectionKind.LLM)
    assert [m.id for m in saved.models] == ["small"]
    assert saved.model == "small"


def _seed_llm(name: str, model: str, models: tuple[connections.ModelSpec, ...] = ()) -> None:
    connections.save_connection(
        connections.Connection(
            name=name,
            kind=connections.ConnectionKind.LLM,
            driver="http",
            endpoint="http://127.0.0.1:9/v1/chat/completions",
            model=model,
            models=models,
        )
    )


def _save(page, name: str) -> connections.Connection:
    page.click("#connform button[type=submit]")
    page.wait_for_selector("#connform", state="detached")
    saved = connections.get_connection(name, connections.ConnectionKind.LLM)
    assert saved is not None
    return saved


def test_saving_a_single_model_connection_keeps_its_list_empty(page):
    """ADR 0052 amendment: an existing single-model connection (empty list) behaves as before —
    the editor shows its model as one row, but saving it unchanged must not store a one-entry
    list (that would make the chat offer a model picker)."""
    _seed_llm("single", "m1")
    page.click("#settingstoggle")
    page.click("[data-conn-edit=single]")
    ids = page.eval_on_selector_all("#cf-modelslist .cm-id", "els => els.map(e => e.value)")
    assert ids == ["m1"]
    saved = _save(page, "single")
    assert saved.model == "m1"
    assert saved.models == ()

    # Adding a second model turns it into a list connection with both ids.
    page.click("[data-conn-edit=single]")
    page.click("#cf-modeladd")
    page.fill("#cf-modelslist .connmodelrow:nth-child(2) .cm-id", "m2")
    saved = _save(page, "single")
    assert [m.id for m in saved.models] == ["m1", "m2"]
    assert saved.model == "m1"


def test_model_editor_keeps_pricing_and_drops_duplicate_ids(page):
    """An id kept from the stored list keeps its pricing entry; a repeated id is saved once."""
    _seed_llm(
        "priced",
        "a",
        (connections.ModelSpec(id="a", pricing={"input": 1.5}), connections.ModelSpec(id="b")),
    )
    page.click("#settingstoggle")
    page.click("[data-conn-edit=priced]")
    page.click("#cf-modeladd")
    page.fill("#cf-modelslist .connmodelrow:nth-child(3) .cm-id", " a ")
    saved = _save(page, "priced")
    assert [m.to_payload() for m in saved.models] == [{"id": "a", "input": 1.5}, {"id": "b"}]
    assert saved.model == "a"
