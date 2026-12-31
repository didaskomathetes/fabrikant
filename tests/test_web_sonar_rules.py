"""Static guards for the Sonar rule families of the web assets (issue #825).

The web UI is plain browser scripts (no build), so the fixes stay green via
static checks here plus the Playwright browser tests:

- ``javascript:S7773`` — no bare ``parseInt`` (only ``Number.parseInt``)
- ``javascript:S2703`` — every file that assigns a cross-file shared global
  declares it (bare ``var``; a second ``let``/``const`` across scripts would
  be a SyntaxError)
- ``Web:InputWithoutLabelCheck`` — every ``<input>``/``<select>``/``<textarea>``
  in index.html is labelled (wrapping/``for`` label or ``aria-label``)
- ``javascript:S2245`` — the single ``Math.random`` (chat request id, UI-only)
  carries a justified ``NOSONAR``
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

from fabrikant import config

WEB_DIR = config.WEB_DIR

_FIRST_PARTY_JS = [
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

# Cross-file shared globals: name -> files that must declare it (the owner with
# its initializer plus every assigning file, Sonar javascript:S2703 per-file).
_SHARED_GLOBALS = {
    "runPanelRec": ["app.js", "loopspec.js", "runview.js", "panels.js"],
    "detailRenderSeq": ["app.js", "memory.js"],
    "loopSpecCache": ["loopspec.js", "memory.js"],
    "geOpenSteps": ["editor.js", "editor-forms.js"],
    "graphSel": ["graph.js", "editor.js"],
    "graphCtxTarget": ["graph.js", "editor.js"],
    "graphCtxClose": ["graph.js", "editor.js"],
    "graphDrill": ["graph.js", "editor.js"],
    "runStream": ["loopspec.js", "runview.js"],
    "runLogPoll": ["loopspec.js", "runview.js"],
}


def _js(name: str) -> str:
    return (WEB_DIR / name).read_text(encoding="utf-8")


def test_no_bare_parse_int():
    """S7773: every first-party script uses Number.parseInt, never the bare global."""
    for name in _FIRST_PARTY_JS:
        src = _js(name)
        bare = re.findall(r"(?<![\w.$])parseInt\s*\(", src)
        assert not bare, f"{name}: bare parseInt (use Number.parseInt), {len(bare)} occurrence(s)"


def test_shared_globals_declared_in_every_assigning_file():
    """S2703: each file that assigns a shared global declares it (var/let/const)."""
    for global_name, files in _SHARED_GLOBALS.items():
        decl = re.compile(rf"\b(?:var|let|const)\s+{re.escape(global_name)}\b")
        for name in files:
            assert decl.search(_js(name)), f"{name}: '{global_name}' assigned but not declared"


class _LabelCollector(HTMLParser):
    """Collects form controls and whether a wrapping <label> is open at their position."""

    def __init__(self) -> None:
        super().__init__()
        self.controls: list[dict] = []  # one entry per <input>/<select>/<textarea>
        self._label_stack: list[dict] = []  # open <label> elements

    def handle_starttag(self, tag: str, attrs: dict) -> None:
        a = dict(attrs)
        if tag == "label":
            self._label_stack.append(a)
        elif tag in ("input", "select", "textarea"):
            self.controls.append(
                {
                    "tag": tag,
                    "id": a.get("id"),
                    "aria-label": a.get("aria-label"),
                    "labelled": bool(self._label_stack),
                }
            )

    def handle_endtag(self, tag: str) -> None:
        if tag == "label" and self._label_stack:
            self._label_stack.pop()

    def handle_startendtag(self, tag: str, attrs: dict) -> None:
        self.handle_starttag(tag, attrs)


def test_all_form_controls_are_labelled():
    """Web:InputWithoutLabelCheck: every control in index.html has a label or aria-label."""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    # label[for] associations are static in index.html; collect them up front
    collector = _LabelCollector()
    collector.feed(html)
    for_attrs = set(re.findall(r'<label[^>]*\bfor="([^"]+)"', html))
    unlabelled = [
        c for c in collector.controls if not c["aria-label"] and not c["labelled"] and c["id"] not in for_attrs
    ]
    assert not unlabelled, f"unlabelled controls: {unlabelled}"
    # the three inputs of issue #825 are labelled via aria-label + i18n
    for input_id in ("login-user", "login-pass", "chatinput"):
        m = re.search(rf'<input[^>]*\bid="{input_id}"[^>]*>', html)
        assert m, f"{input_id} not found in index.html"
        assert "aria-label=" in m.group(0), f"{input_id}: missing aria-label"
        assert "data-i18n-aria=" in m.group(0), f"{input_id}: missing data-i18n-aria"


def test_math_random_is_silenced_with_justification():
    """S2245: the only Math.random (chat request id) carries a same-line NOSONAR + reason."""
    lines = _js("panels.js").splitlines()
    hits = [line for line in lines if "Math.random(" in line]
    assert len(hits) == 1, f"expected exactly one Math.random usage, found {len(hits)}"
    assert "NOSONAR" in hits[0], "Math.random line lacks the NOSONAR suppression (must be same-line)"
    assert "javascript:S2245" in hits[0], "NOSONAR should name the rule"
    # the justification comment sits directly above the suppressed line
    idx = next(i for i, line in enumerate(lines) if "Math.random(" in line)
    assert "S2245" in lines[idx - 1] or "security-relevant" in lines[idx - 1], "missing reason comment"
