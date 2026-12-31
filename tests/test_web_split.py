"""The web frontend is split along the former app.js sections (plain scripts, no build).

Checked statically (no browser):
- index.html loads the split files in dependency order
- every loaded file exists and stays a reviewable size
- no ``sort()`` without a comparator (javascript:S2871) and no floating async
  calls without ``void``/``await`` (javascript:S9383) on all async-declared
  functions of the split files — not even as a bare callback reference to
  ``addEventListener``/``setInterval``/``setTimeout``
- ``biome.json`` covers all split files (not only ``app.js``)
"""

import fnmatch
import json
import re

from fabrikant import config

WEB_DIR = config.WEB_DIR

# Load order as in index.html: dashboard (standalone) first, then the
# app.js sections in their original order (panels.js contains the boot).
EXPECTED_SCRIPTS = [
    "dashboard.js",
    "cardstyle.js",
    "flowmap.js",
    "app.js",
    "inbox.js",
    "memory.js",
    "history.js",
    "start.js",
    "graph.js",
    "editor.js",
    "editor-forms.js",
    "loopspec.js",
    "runview.js",
    "panels.js",
]


def _async_function_names() -> set[str]:
    """All names declared as ``async function`` in the split files.

    Checks all declared async loaders/handlers (javascript:S9383) — also new
    ones, without maintaining a list. ``api`` is included: its few composed
    calls (multi-line ``await Promise.all([...])``, multi-line ``.catch``
    chains, return via ``postJson``) are detected by
    ``test_no_floating_async_calls`` via context windows around the call.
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
        assert (WEB_DIR / name).is_file(), f"{name} loaded in index.html but does not exist"


def test_each_split_file_stays_reviewable():
    for name in EXPECTED_SCRIPTS:
        assert len(_js(name).splitlines()) < 1000, f"{name} has grown back into a monolith"


def test_bytext_is_defined_before_the_memory_sort_uses_it():
    """byText is in inbox.js; memory.js (loaded later) uses it as a sort comparator."""
    assert "const byText" in _js("inbox.js")
    assert "[...names].sort(byText)" in _js("memory.js")
    assert EXPECTED_SCRIPTS.index("inbox.js") < EXPECTED_SCRIPTS.index("memory.js")


def test_no_sort_without_comparator():
    offenders = []
    for name in EXPECTED_SCRIPTS:
        for i, line in enumerate(_js(name).splitlines(), 1):
            if re.search(r"\.sort\(\s*\)", line):
                offenders.append(f"{name}:{i}: {line.strip()}")
    assert not offenders, "sort() without a comparator (S2871):\n" + "\n".join(offenders)


def test_no_floating_async_calls():
    async_names = _async_function_names()
    assert async_names, "no async functions found — the S9383 guard checks nothing"
    # The S9383 spots flagged in review must be covered by the guard:
    # the guard derives the names from the ``async function`` declarations
    # (no maintained allowlist), so these names must never be missing.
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
                    continue  # the declaration itself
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
    assert not offenders, "Floating async calls without void/await (S9383):\n" + "\n".join(offenders)


def test_no_bare_async_callbacks():
    """An async function as a bare callback reference (``addEventListener("click", openSettings)``,
    ``setInterval(refreshSchedule, …)``) creates a floating promise that the call guard
    above does not see — it belongs in a ``() => void …()`` wrapper."""
    async_names = _async_function_names() - {"api"}  # "api" appears in path strings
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
    assert not offenders, "Async functions passed bare as callbacks (S9383):\n" + "\n".join(offenders)


def test_biome_covers_all_split_scripts():
    """biome.json must lint all split files, not only app.js/dashboard.js."""
    biome = json.loads((WEB_DIR.parent.parent.parent / "biome.json").read_text(encoding="utf-8"))
    includes = biome.get("files", {}).get("includes", [])
    for name in EXPECTED_SCRIPTS:
        target = f"src/fabrikant/web/{name}"
        # ``**/`` means "zero or more directories" in Biome — fnmatch knows no such thing.
        variants = [
            v
            for pat in includes
            if not pat.startswith("!")
            for v in {pat, pat.replace("/**/", "/"), pat.replace("**/", "")}
        ]
        assert any(fnmatch.fnmatch(target, pat) for pat in variants), (
            f"{name} not in biome.json files.includes: {includes}"
        )


def test_boot_sequence_stays_in_the_last_script():
    assert "void i18nReady.then(initSession).catch" in _js(EXPECTED_SCRIPTS[-1])
    for name in EXPECTED_SCRIPTS[:-1]:
        assert "i18nReady.then(initSession)" not in _js(name), f"the boot sequence belongs in {EXPECTED_SCRIPTS[-1]}"
