"""Backend i18n: the en/de catalogs have the same keys; fallbacks."""

from fabrikant import i18n
from fabrikant.messages import de, en


def test_catalogs_have_identical_keys():
    assert de.MESSAGES.keys() == en.MESSAGES.keys()


def test_placeholders_match():
    import string

    def fields(s):
        return {f for _, f, _, _ in string.Formatter().parse(s) if f}

    for key, de_text in de.MESSAGES.items():
        assert fields(de_text) == fields(en.MESSAGES[key]), key


def test_lang_selection_and_fallback(monkeypatch):
    monkeypatch.delenv("FABRIKANT_LANG", raising=False)
    assert i18n.current_lang() == "en"
    assert i18n.t("approval.why") == "why"
    monkeypatch.setenv("FABRIKANT_LANG", "DE")
    assert i18n.current_lang() == "de"
    assert i18n.t("approval.why") != "why"
    monkeypatch.setenv("FABRIKANT_LANG", "xx")
    assert i18n.current_lang() == "en"
    assert i18n.t("no.such.key") == "no.such.key"
    assert i18n.t("approval.tier_what", tier=2).startswith("Tier 2")


def test_all_used_keys_exist_and_no_unused_keys():
    import re
    from pathlib import Path

    src = Path(i18n.__file__).parent
    # Packaged helper scripts also use the catalog and live under the repository's scripts/ in a checkout.
    roots = [src, src.parents[1] / "scripts"]
    used = set()
    constants: list[tuple[str, str]] = []
    texts = []
    for f in (f for root in roots if root.is_dir() for f in root.rglob("*.py")):
        if "messages" in f.parts:
            continue
        text = f.read_text(encoding="utf-8")
        texts.append(text)
        used |= set(re.findall(r"\b_?t\(\s*[\"']([a-z0-9_.]+)[\"']", text))
        used |= set(re.findall(r"\bi18n\.t\(\s*[\"']([a-z0-9_.]+)[\"']", text))
        constants.extend(re.findall(r"^\s*([A-Z_][A-Z0-9_]*)\s*=\s*[\"']([a-z0-9_.]+)[\"']", text, re.M))
    # Collect the constants passed to t() once: one search per constant and file took a minute.
    passed_name = re.compile(r"\b_?t\(\s*(?:[A-Za-z_][A-Za-z0-9_]*(?:\(\))?\.)*([A-Za-z_][A-Za-z0-9_]*)\b")
    passed = {name for text in texts for name in passed_name.findall(text)}
    used |= {key for name, key in constants if name in passed}
    from fabrikant.approval import _TEXT_FIELDS

    used |= {f"approval.{name}" for name in _TEXT_FIELDS}  # built dynamically in approval.py

    catalog = set(de.MESSAGES)
    assert used - catalog == set(), "keys used but not in the catalog"
    assert catalog - used == set(), "unused catalog keys"
