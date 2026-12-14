"""Das Web-Frontend ist entlang der ehemaligen app.js-Sektionen gesplittet (Plain Scripts, kein Build).

Geprüft wird statisch (kein Browser):
- index.html lädt die Split-Dateien in der Abhängigkeits-Reihenfolge
- jede geladene Datei existiert und bleibt überschaubar groß
- kein ``sort()`` ohne Komparator (javascript:S2871) und keine freischwebenden
  Async-Aufrufe ohne ``void``/``await`` (javascript:S9383) an den bekannten Loadern
"""

import re

from fabrikant import config

WEB_DIR = config.WEB_DIR

# Lade-Reihenfolge wie in index.html: dashboard (eigenständig) zuerst, danach die
# app.js-Sektionen in ihrer ursprünglichen Reihenfolge (panels.js enthält den Boot).
EXPECTED_SCRIPTS = [
    "dashboard.js",
    "app.js",
    "inbox.js",
    "memory.js",
    "history.js",
    "graph.js",
    "editor.js",
    "loopspec.js",
    "runview.js",
    "panels.js",
]

# Async-Loader, deren Promise ein Aufrufer nie still fallen lassen darf.
FLOATING_CALL = re.compile(
    r"^\s*(?:refresh|refreshLlm|refreshInbox|loadInboxDetail|loadPast|loadMemoryDetail|loadMemoryList"
    r"|loadHistory|loadTrace|testConnection|resumeDecidedRun|inboxDecide|respondRequest|answerRequest"
    r"|toggleFullFile|loadDashboard|deleteConnection)\s*\("
)


def _script_srcs() -> list[str]:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    return [s for s in re.findall(r'<script src="/([^"]+)"></script>', html) if not s.startswith("vendor/")]


def _js(name: str) -> str:
    return (WEB_DIR / name).read_text(encoding="utf-8")


def test_index_loads_split_scripts_in_dependency_order():
    assert _script_srcs() == EXPECTED_SCRIPTS


def test_every_loaded_script_exists():
    for name in EXPECTED_SCRIPTS:
        assert (WEB_DIR / name).is_file(), f"{name} in index.html geladen, aber nicht vorhanden"


def test_each_split_file_stays_reviewable():
    for name in EXPECTED_SCRIPTS:
        assert len(_js(name).splitlines()) < 1000, f"{name} ist wieder zu einem Monolithen gewachsen"


def test_bytext_is_defined_before_the_memory_sort_uses_it():
    """byText steht in inbox.js; memory.js (später geladen) nutzt ihn als sort-Komparator."""
    assert "const byText" in _js("inbox.js")
    assert "[...names].sort(byText)" in _js("memory.js")
    assert EXPECTED_SCRIPTS.index("inbox.js") < EXPECTED_SCRIPTS.index("memory.js")


def test_no_sort_without_comparator():
    offenders = []
    for name in EXPECTED_SCRIPTS:
        for i, line in enumerate(_js(name).splitlines(), 1):
            if re.search(r"\.sort\(\s*\)", line):
                offenders.append(f"{name}:{i}: {line.strip()}")
    assert not offenders, "sort() ohne Komparator (S2871):\n" + "\n".join(offenders)


def test_no_floating_async_calls():
    offenders = []
    for name in EXPECTED_SCRIPTS:
        for i, line in enumerate(_js(name).splitlines(), 1):
            if FLOATING_CALL.search(line):
                offenders.append(f"{name}:{i}: {line.strip()}")
    assert not offenders, "Freischwebende Async-Aufrufe ohne void/await (S9383):\n" + "\n".join(offenders)


def test_boot_sequence_stays_in_the_last_script():
    assert "void i18nReady.then(initSession).catch" in _js(EXPECTED_SCRIPTS[-1])
    for name in EXPECTED_SCRIPTS[:-1]:
        assert "i18nReady.then(initSession)" not in _js(name), f"Boot-Sequenz gehört in {EXPECTED_SCRIPTS[-1]}"
