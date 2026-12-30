"""i18n catalogs (ADR 0049, issue #370): de/en stay complete and consistent.

Static checks of the web files (no browser):
- de.json and en.json have exactly the same keys
- every t("…") key used in the UI scripts exists in both catalogs
- every data-i18n* attribute in web/index.html and web/api-docs.html exists in both catalogs
- no hard-coded locale strings (de-DE) in web/
"""

import json
import re

import pytest

from fabrikant import config
from fabrikant.messages import de, en

WEB_DIR = config.WEB_DIR
I18N_DIR = WEB_DIR / "i18n"
LANGS = ("de", "en")


def _catalog(lang: str) -> dict[str, str]:
    return json.loads((I18N_DIR / f"{lang}.json").read_text(encoding="utf-8"))


def _app_js() -> str:
    """All first-party scripts loaded by the web UI pages (index.html and api-docs.html, without vendor/)."""
    srcs = []
    for page in _html_pages().values():
        srcs.extend(re.findall(r'<script src="/([^"]+)"></script>', page))
    return "\n".join(
        (WEB_DIR / s).read_text(encoding="utf-8") for s in dict.fromkeys(srcs) if not s.startswith("vendor/")
    )


def _html_pages() -> dict[str, str]:
    return {name: (WEB_DIR / name).read_text(encoding="utf-8") for name in ("index.html", "api-docs.html")}


def _index_html() -> str:
    return _html_pages()["index.html"]


def test_catalogs_exist_and_are_valid_json():
    for lang in LANGS:
        path = I18N_DIR / f"{lang}.json"
        assert path.is_file(), f"{path} is missing"
        data = _catalog(lang)
        assert data, f"{path} is empty"
        assert all(isinstance(v, str) for v in data.values()), f"{path}: all values must be strings"


def test_catalogs_have_identical_keys():
    de, en = _catalog("de"), _catalog("en")
    assert set(de) == set(en), (
        f"key mismatch: only in de: {sorted(set(de) - set(en))}, only in en: {sorted(set(en) - set(de))}"
    )


def test_no_hardcoded_locale_in_web_dir():
    """No hard-coded de-DE (or other BCP-47 locale) in the web files."""
    for path in WEB_DIR.rglob("*"):
        if path.suffix not in (".js", ".html", ".css"):
            continue
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\bde-DE\b", text), f"{path}: hard-coded locale 'de-DE'"


def _t_keys_in_app_js() -> set[str]:
    """All static t("key") calls in app.js.

    Captures three forms of the first argument:
    - String literal: t("key", …) or tOr("key", fallback)
    - Template literal: t(`prefix${…}`) → static prefix (prefix matching)
    - Ternary: t(cond ? "a" : "b", …) → both branches
    Dynamic calls (t(el.dataset.i18n)) yield no static key."""
    src = _app_js()
    keys: set[str] = set()
    for m in re.finditer(r"(?<![\w.])t(?:Or)?\(\s*\"([^\"]+)\"", src):
        keys.add(m.group(1))
    for m in re.finditer(r"(?<![\w.])t(?:Or)?\(\s*`([^`$]+)\$\{", src):
        keys.add(m.group(1) + "*")  # prefix placeholder
    for m in re.finditer(r"(?<![\w.])t(?:Or)?\([^()]*\?\s*\"([^\"]+)\"\s*:\s*\"([^\"]+)\"", src):
        keys.add(m.group(1))
        keys.add(m.group(2))
    return keys


def test_all_t_keys_exist_in_both_catalogs():
    de, en = _catalog("de"), _catalog("en")
    missing = []
    for key in sorted(_t_keys_in_app_js()):
        if key.endswith("*"):
            prefix = key[:-1]
            if not any(k.startswith(prefix) for k in de):
                missing.append(f"{key} (prefix, no key in de)")
            if not any(k.startswith(prefix) for k in en):
                missing.append(f"{key} (prefix, no key in en)")
        else:
            if key not in de:
                missing.append(f"{key} (missing in de)")
            if key not in en:
                missing.append(f"{key} (missing in en)")
    assert not missing, "t() keys without a catalog entry: " + ", ".join(missing)


def _data_i18n_keys_in_html() -> set[str]:
    keys: set[str] = set()
    for attr in ("data-i18n", "data-i18n-ph", "data-i18n-title", "data-i18n-aria"):
        for src in _html_pages().values():
            keys.update(re.findall(rf'{attr}="([^"]+)"', src))
    return keys


def test_all_data_i18n_keys_exist_in_both_catalogs():
    de, en = _catalog("de"), _catalog("en")
    missing = [k for k in sorted(_data_i18n_keys_in_html()) if k not in de or k not in en]
    assert not missing, "data-i18n keys without a catalog entry: " + ", ".join(missing)


def test_no_unused_catalog_keys():
    """Every catalog key is used in the UI scripts (t()) or pages (data-i18n*)."""
    de = _catalog("de")
    used = _t_keys_in_app_js() | _data_i18n_keys_in_html()
    unused = []
    for key in sorted(de):
        if key in used:
            continue
        if any(u.endswith("*") and key.startswith(u[:-1]) for u in used):
            continue
        unused.append(key)
    assert not unused, "unused catalog keys: " + ", ".join(unused)


@pytest.mark.parametrize("lang", LANGS)
def test_inbox_kind_labels_are_unique(lang):
    """#395: two kinds with one label read as one option twice in the inbox kind filter."""
    labels: dict[str, list[str]] = {}
    for key, value in _catalog(lang).items():
        if key.startswith("inbox.kind."):
            labels.setdefault(value, []).append(key)
    dupes = {label: keys for label, keys in labels.items() if len(keys) > 1}
    assert not dupes, f"{lang}: inbox.kind.* labels used twice: {dupes}"


def test_langtoggle_button_exists_in_index_html():
    assert 'id="langtoggle"' in _index_html(), "language toggle missing from the header"


def test_i18n_catalogs_are_served_by_server(live_server):
    """The server serves the catalogs at /i18n/{lang}.json (WEB_DIR static)."""
    import urllib.request

    url = live_server()
    for lang in LANGS:
        with urllib.request.urlopen(f"{url}/i18n/{lang}.json") as r:
            assert r.status == 200
            served = json.loads(r.read().decode("utf-8"))
        assert served == _catalog(lang), f"/i18n/{lang}.json differs from the file"


@pytest.mark.parametrize("lang", LANGS)
def test_catalog_placeholders_match(lang):
    """{Placeholders} in the de and en values of a key must be identical."""
    de, en = _catalog("de"), _catalog("en")
    for key in de:
        de_ph = set(re.findall(r"\{(\w+)\}", de[key]))
        en_ph = set(re.findall(r"\{(\w+)\}", en[key]))
        assert de_ph == en_ph, f"{key}: placeholders de={sorted(de_ph)} ≠ en={sorted(en_ph)}"


@pytest.mark.parametrize("page", ["index.html", "api-docs.html"])
def test_document_language_matches_the_static_fallback_text(page):
    """Before (or without) JavaScript, assistive technology reads the static labels in the language of
    `<html lang>`: it must name the language those labels are written in (the runtime switch sets it later)."""
    import html

    src = _html_pages()[page]
    lang = re.search(r'<html lang="([^"]+)"', src)
    assert lang is not None
    catalog = _catalog(lang.group(1))
    pairs = re.findall(r'data-i18n="([^"]+)"[^>]*>([^<]+)<', src)
    assert pairs
    assert [k for k, text in pairs if catalog.get(k) != html.unescape(text).strip()] == []


def _code_spans(text: str) -> list[str]:
    """Backticked commands of a message; `<…>`, `[…]` and `{…}` arguments (translatable) normalised."""
    return sorted(re.sub(r"<[^>]*>|\[[^\]]*\]|\{[^}]*\}", "_", span) for span in re.findall(r"`([^`\n]+)`", text))


def _catalog_pairs() -> list[tuple[str, str, str]]:
    web = {lang: json.loads((WEB_DIR / "i18n" / f"{lang}.json").read_text(encoding="utf-8")) for lang in LANGS}
    return [
        (key, catalog["en"][key], catalog["de"][key])
        for catalog in ({"en": en.MESSAGES, "de": de.MESSAGES}, web)
        for key in catalog["en"]
    ]


def test_commands_are_not_translated():
    differing = {key for key, english, german in _catalog_pairs() if _code_spans(english) != _code_spans(german)}
    assert not differing


@pytest.mark.parametrize("lang", LANGS)
def test_chat_input_sample_uses_the_canonical_command(lang):
    catalog = json.loads((WEB_DIR / "i18n" / f"{lang}.json").read_text(encoding="utf-8"))
    assert " run my-app lint " in catalog["chat.inputPlaceholder"]
