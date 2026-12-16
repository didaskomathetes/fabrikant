"""Das Web-Frontend ist entlang der ehemaligen app.js-Sektionen gesplittet (Plain Scripts, kein Build).

Geprüft wird statisch (kein Browser):
- index.html lädt die Split-Dateien in der Abhängigkeits-Reihenfolge
- jede geladene Datei existiert und bleibt überschaubar groß
- kein ``sort()`` ohne Komparator (javascript:S2871) und keine freischwebenden
  Async-Aufrufe ohne ``void``/``await`` (javascript:S9383) an allen async
  deklarierten Funktionen der Split-Dateien — auch nicht als nackte
  Callback-Referenz an ``addEventListener``/``setInterval``/``setTimeout``
- ``biome.json`` deckt alle Split-Dateien ab (nicht nur ``app.js``)
"""

import fnmatch
import json
import re

from fabrikant import config

WEB_DIR = config.WEB_DIR

# Lade-Reihenfolge wie in index.html: dashboard (eigenständig) zuerst, danach die
# app.js-Sektionen in ihrer ursprünglichen Reihenfolge (panels.js enthält den Boot).
EXPECTED_SCRIPTS = [
    "dashboard.js",
    "cardstyle.js",
    "flowmap.js",
    "app.js",
    "inbox.js",
    "memory.js",
    "history.js",
    "graph.js",
    "editor.js",
    "editor-forms.js",
    "loopspec.js",
    "runview.js",
    "panels.js",
]


def _async_function_names() -> set[str]:
    """Alle Namen, die in den Split-Dateien als ``async function`` deklariert sind.

    Geprüft werden alle deklariert async Loader/Handler (javascript:S9383) —
    auch neue, ohne dass eine Liste gepflegt werden muss. ``api`` ist
    eingeschlossen: Seine wenigen komponierten Aufrufe (mehrzeiliges
    ``await Promise.all([...])``, mehrzeilige ``.catch``-Ketten, Rückgabe
    durch ``postJson``) erkennt ``test_no_floating_async_calls`` über
    Kontext-Fenster um den Aufruf.
    """
    names: set[str] = set()
    for name in EXPECTED_SCRIPTS:
        names.update(re.findall(r"async function (\w+)\s*\(", _js(name)))
    return names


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
    async_names = _async_function_names()
    assert async_names, "keine async-Funktionen gefunden — S9383-Guard prüft nichts"
    # Die im Review beanstandeten S9383-Stellen müssen vom Guard erfasst sein:
    # der Guard leitet die Namen aus den ``async function``-Deklarationen ab
    # (keine gepflegte Allowlist), diese Namen dürfen also nie fehlen.
    assert {
        "loadTranscript",
        "openLoopSpec",
        "loadGraph",
        "prefetchLoopSpecs",
        "renderGraphWithFields",
        "startRun",
        "pollRunById",
    } <= async_names
    call = re.compile(r"\b(" + "|".join(sorted(async_names)) + r")\s*\(")
    offenders = []
    for name in EXPECTED_SCRIPTS:
        lines = _js(name).splitlines()
        # Full-line comments may mention a loader; a trailing comment may too.
        codes = ["" if line.lstrip().startswith("//") else line.split(" //", 1)[0] for line in lines]
        for i, code in enumerate(codes):
            for m in call.finditer(code):
                if re.search(rf"async function {m.group(1)}\b", code):
                    continue  # die Deklaration selbst
                prefix = code[: m.start()]
                # ``return`` counts as handled only via the caller: a sync
                # caller that ignores the result drops the promise silently.
                if re.search(r"(?:await|void)\s*$", prefix):
                    continue
                if prefix.rstrip().endswith("=>"):
                    continue  # the arrow returns the promise to its composer (postJson)
                # .then/.catch may sit on a following line — scan to the statement end.
                window = code[m.end() :]
                j = i + 1
                while ";" not in window and j < len(codes) and j <= i + 6:
                    window += "\n" + codes[j]
                    j += 1
                window = window.split(";", 1)[0]
                if ".then(" in window or ".catch(" in window:
                    continue
                # Composed over several lines: await Promise.all([ api(...), ... ])
                context = "\n".join(codes[max(0, i - 5) : i] + [prefix])
                context = context[context.rfind(";") + 1 :]
                if "await" in context and "Promise.all(" in context:
                    continue
                offenders.append(f"{name}:{i + 1}: {lines[i].strip()}")
                break
    assert not offenders, "Freischwebende Async-Aufrufe ohne void/await (S9383):\n" + "\n".join(offenders)


def test_no_bare_async_callbacks():
    """Eine async-Funktion als nackte Callback-Referenz (``addEventListener("click", openSettings)``,
    ``setInterval(refreshSchedule, …)``) erzeugt eine freischwebende Promise, die der
    Aufruf-Guard oben nicht sieht — sie gehört in einen ``() => void …()``-Wrapper."""
    async_names = _async_function_names() - {"api"}  # "api" taucht in Pfadstrings auf
    offenders = []
    for name in EXPECTED_SCRIPTS:
        lines = _js(name).splitlines()
        codes = ["" if line.lstrip().startswith("//") else line.split(" //", 1)[0] for line in lines]
        for i, code in enumerate(codes):
            if not re.search(r"addEventListener|setInterval|setTimeout", code):
                continue
            for m in re.finditer(r"\b(\w+)\b(?!\s*\()", code):
                if m.group(1) in async_names:
                    offenders.append(f"{name}:{i + 1}: {lines[i].strip()}")
                    break
    assert not offenders, "Async-Funktionen nackt als Callback übergeben (S9383):\n" + "\n".join(offenders)


def test_biome_covers_all_split_scripts():
    """biome.json muss alle Split-Dateien linten, nicht nur app.js/dashboard.js."""
    biome = json.loads((WEB_DIR.parent.parent.parent / "biome.json").read_text(encoding="utf-8"))
    includes = biome.get("files", {}).get("includes", [])
    for name in EXPECTED_SCRIPTS:
        target = f"src/fabrikant/web/{name}"
        # ``**/`` meint in Biome "null oder mehr Verzeichnisse" — fnmatch kennt das nicht.
        variants = [
            v
            for pat in includes
            if not pat.startswith("!")
            for v in {pat, pat.replace("/**/", "/"), pat.replace("**/", "")}
        ]
        assert any(fnmatch.fnmatch(target, pat) for pat in variants), (
            f"{name} nicht in biome.json files.includes: {includes}"
        )


def test_boot_sequence_stays_in_the_last_script():
    assert "void i18nReady.then(initSession).catch" in _js(EXPECTED_SCRIPTS[-1])
    for name in EXPECTED_SCRIPTS[:-1]:
        assert "i18nReady.then(initSession)" not in _js(name), f"Boot-Sequenz gehört in {EXPECTED_SCRIPTS[-1]}"
