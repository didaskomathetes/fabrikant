"""Browser tests (Playwright/Chromium) for the flow map view (ADR 0092).

A spec with a hand-off chain (sweep → refine → develop → review, PR merged) and a trigger nothing feeds. Checks:
the project header links to ``#/flow/<project>``; the map draws loops, entry, external and exit nodes with hand-off
edges; a click selects a node (URL ``node=``), fades unrelated nodes and opens the focus panel with fed-by and
hands-on lists; "steps ▸" drills into the loop's step chain (URL ``loop=``); the finder jumps to a loop; back
returns to the previous position.
"""

from __future__ import annotations

import pytest

from fabrikant import config

pytestmark = pytest.mark.browser

SPEC_YAML = """\
name: flowtest
root: __ROOT__
github: o/r
loops:
  sweep:
    description: files refactor issues
    triggers: [{type: cron, cron: "0 6 * * *"}]
    steps:
      - {type: issue, action: create, title: t, labels: [fabrikant]}
  refine:
    triggers: [{type: on_issue, labels: [fabrikant]}]
    steps:
      - {type: shell, name: think, cmd: "true"}
      - {type: issue, action: label, name: ready, labels: [ready]}
  develop:
    triggers: [{type: on_issue, labels: [fabrikant, ready]}]
    steps:
      - {type: pr, name: open-pr, labels: [dev]}
  review:
    triggers: [{type: on_pr, labels: [dev]}]
    steps:
      - {type: pr_merge, approval: true}
  escalate:
    triggers: [{type: on_pr, labels: [needs human]}]
    steps:
      - {type: shell, cmd: "true"}
"""

# A spec whose hand-offs come from `edit` steps: the edge/step text must carry the state semantics
# — a close is not a no-op label, and the labels the step adds still show. The schema pins `state`
# to open/closed, so the edit step uses a literal close.
EDIT_SPEC_YAML = """\
name: flowtest
root: __ROOT__
github: o/r
loops:
  closer:
    triggers: [{type: on_pr, labels: [dev]}]
    steps:
      - {type: issue, action: edit, number: "{pr_number}", state: closed}
      - {type: issue, action: label, number: "{pr_number}", labels: [done]}
  archive:
    triggers: [{type: on_pr, labels: [done], states: [closed]}]
    steps:
      - {type: shell, cmd: "true"}
"""


@pytest.fixture
def fabrikant_home(tmp_path, monkeypatch):
    home = tmp_path / "fabrikant_home"
    for sub in ("projects", "runs", "state"):
        (home / sub).mkdir(parents=True)
    (home / "projects" / "flowtest.fabrikant.yaml").write_text(SPEC_YAML.replace("__ROOT__", str(home)))
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    monkeypatch.setattr(config, "STATE_DIR", home / "state")
    return home


@pytest.fixture
def page(fabrikant_home, live_server):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1400, "height": 900})
        pg.add_init_script("Object.defineProperty(navigator, 'language', {value: 'en-US'});")
        pg.goto(live_server())
        pg.wait_for_selector("#projects .project")
        yield pg
        browser.close()


def _wait_drawn(page):
    page.wait_for_function("typeof flow !== 'undefined' && flow.cy !== null && flow.drawn !== ''", timeout=5000)
    page.wait_for_timeout(300)


def _ids(page, selector):
    return page.evaluate(f"flow.cy.elements('{selector}').map((e) => e.id()).sort()")


def _tap(page, node_id):
    # void: never return a Cytoscape object from evaluate — Playwright serializes it.
    page.evaluate(f"void flow.cy.getElementById('{node_id}').emit('tap')")
    page.wait_for_function(f"location.hash.includes('node={node_id.replace(':', '%3A')}')", timeout=3000)


def test_flow_map_navigation(page):
    page.click("#projects .project")
    page.click(".detailtabs button:has-text('flow')")
    page.wait_for_function("location.hash === '#/flow/flowtest'")
    _wait_drawn(page)
    # Flow is a view mode of the project page: sidebar and header stay, the mode control shows it.
    assert page.is_visible("#projects") and page.is_visible("#detail #flowhost")
    assert page.inner_text(".detailtabs button.active").strip() == "Flow"

    nodes = _ids(page, "node")
    assert {
        "loop:sweep",
        "loop:refine",
        "loop:develop",
        "loop:review",
        "entry:sweep:0",
        "external:escalate:0",
        "exit:human",
        "exit:merged",
    } <= set(nodes)
    edges = page.evaluate("flow.cy.edges('[kind=\"handoff\"]').map((e) => e.source().id() + '>' + e.target().id())")
    assert sorted(edges) == ["loop:develop>loop:review", "loop:refine>loop:develop", "loop:sweep>loop:refine"]
    label = page.evaluate("flow.cy.edges('[source=\"loop:refine\"][kind=\"handoff\"]').data('label')")
    assert label == "issue +ready"

    # Select: path stays lit, the rest fades, the panel lists both directions.
    _tap(page, "loop:develop")
    assert page.evaluate("flow.cy.getElementById('loop:refine').hasClass('faded')") is False
    assert page.evaluate("flow.cy.getElementById('external:escalate:0').hasClass('faded')") is True
    panel = page.inner_text("#flowpanel").lower()
    assert "fed by" in panel and "refine" in panel and "hands on to" in panel and "review" in panel

    # Drill into the loop's steps.
    page.click("#flowpanel button:has-text('steps')")
    page.wait_for_function("location.hash.includes('loop=develop')")
    _wait_drawn(page)
    assert "step:develop:0" in _ids(page, "node")
    assert page.evaluate("flow.cy.getElementById('step:develop:0').data('kind')") == "pstep"
    _tap(page, "step:develop:0")
    assert "new PR [dev]" in page.inner_text("#flowpanel")

    # Tapping a chain edge (no aggregated `edges` array) must not raise a page error.
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    chain = page.evaluate("flow.cy.edges('[kind=\"next\"]')[0].id()")
    page.evaluate(f"void flow.cy.getElementById('{chain}').emit('tap')")
    page.wait_for_timeout(100)
    assert errors == []

    # Finder jumps to another loop; back returns.
    page.fill("#flow-find", "refine")
    page.dispatch_event("#flow-find", "change")
    page.wait_for_function("location.hash.includes('loop=refine')")
    page.go_back()
    page.wait_for_function("location.hash.includes('loop=develop')")

    # The chip leads back to the overview, the develop card selected.
    page.click("#flow-back [data-act='flow-overview']")
    page.wait_for_function("location.hash === '#/flow/flowtest?node=loop%3Adevelop'")

    # Edge labels are always shown and do not overlap.
    _wait_drawn(page)
    boxes = page.evaluate(
        "flow.cy.edges().filter((e) => e.data('label')).map((e) => {"
        " const b = e.boundingBox({includeNodes: false, includeEdges: false, includeLabels: true,"
        " includeMainLabels: true, includeSourceLabels: false, includeTargetLabels: false});"
        " return [b.x1, b.y1, b.x2, b.y2, e.style('text-opacity')]; })"
    )
    assert boxes and all(float(b[4]) == 1 for b in boxes)
    for i, a in enumerate(boxes):
        for b in boxes[i + 1 :]:
            assert not (a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]), (a, b)

    # Leaving the mode: list shows the loops again, the URL leaves the flow route.
    page.click(".detailtabs button:has-text('Runs')")
    page.wait_for_selector("#detail .loop")
    assert not page.evaluate("location.hash").startswith("#/flow")


def test_flow_external_and_unknown_loop(page):
    page.goto(page.url.split("#")[0] + "#/flow/flowtest?node=external%3Aescalate%3A0")
    _wait_drawn(page)
    page.wait_for_selector("#flowpanel:not(.hidden)")
    assert "No loop of this project" in page.inner_text("#flowpanel")
    page.goto(page.url.split("#")[0] + "#/flow/flowtest?loop=nope")
    page.wait_for_selector("#flowcanvas .graphmsg.err")
    assert "nope" in page.inner_text("#flowcanvas")


def test_flow_panels_without_a_selected_node_close(page):
    """Edge and issue-memory panels have no URL state: ✕ and Esc must close them anyway (regression)."""
    page.goto(page.url.split("#")[0] + "#/flow/flowtest")
    _wait_drawn(page)
    edge = page.evaluate("flow.cy.edges('[kind=\"handoff\"]')[0].id()")
    page.evaluate(f"void flow.cy.getElementById('{edge}').emit('tap')")
    page.wait_for_selector("#flowpanel:not(.hidden)")
    page.click("#flowpanel [data-act='flow-close']")
    page.wait_for_selector("#flowpanel.hidden", state="attached")
    page.evaluate(f"void flow.cy.getElementById('{edge}').emit('tap')")
    page.wait_for_selector("#flowpanel:not(.hidden)")
    page.keyboard.press("Escape")
    page.wait_for_selector("#flowpanel.hidden", state="attached")
    assert "node=" not in page.evaluate("location.hash")


def test_reload_redraws_a_spec_edit_that_keeps_the_counts(page, fabrikant_home):
    """reloadFlow clears the draw cache: a spec edit with equal node/edge counts must still redraw (regression).

    The rename keeps every node and edge count — only the ids change — so a cache keyed on the counts alone
    would leave the old graph drawn while the panels already read the new data."""
    page.goto(page.url.split("#")[0] + "#/flow/flowtest")
    _wait_drawn(page)
    assert page.evaluate("flow.cy.getElementById('loop:refine').length > 0")
    spec = fabrikant_home / "projects" / "flowtest.fabrikant.yaml"
    spec.write_text(SPEC_YAML.replace("__ROOT__", str(fabrikant_home)).replace("  refine:", "  polish:"))
    page.click("[data-act='flow-reload']")
    page.wait_for_function(
        "typeof flow !== 'undefined' && flow.cy !== null && flow.cy.getElementById('loop:polish').length > 0",
        timeout=5000,
    )
    assert page.evaluate("flow.cy.getElementById('loop:refine').empty()")


def test_graph_edit_round_trip_invalidates_the_flow_map(page, fabrikant_home):
    """The advertised round trip Flow -> "edit in graph" -> save -> Flow must show the edited spec:
    a successful graph save invalidates the flow cache, so re-entering Flow refetches instead of
    redrawing the pre-edit map."""
    page.goto(page.url.split("#")[0] + "#/flow/flowtest")
    _wait_drawn(page)
    assert page.evaluate("flow.cy.getElementById('loop:refine').length > 0")

    # The round trip's first leg: select the loop, "edit in graph" opens the graph editor.
    _tap(page, "loop:refine")
    page.click("#flowpanel [data-act='flow-edit']")
    page.wait_for_function("document.querySelector('#graphcanvas')._cy !== null", timeout=5000)
    page.wait_for_timeout(800)  # the layout animation settles before a mouse click lands

    # Rename the loop in the editor and save (card save button, en-US "💾 save").
    xy = page.evaluate(
        """(id) => {
            const el = document.querySelector('#graphcanvas');
            const pos = el._cy.nodes('[id="' + id + '"]').renderedPosition();
            const r = el.getBoundingClientRect();
            return { x: r.left + pos.x, y: r.top + pos.y };
        }""",
        "loop:flowtest:refine",
    )
    page.mouse.click(xy["x"], xy["y"], button="right")
    page.wait_for_function("!document.querySelector('#graphctx').classList.contains('hidden')", timeout=3000)
    page.click("#graphctx button:has-text('edit')")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    page.fill("#graphnode input[data-gn='name']", "polish")
    page.click("#graphnode button:has-text('save')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    assert "polish:" in (fabrikant_home / "projects" / "flowtest.fabrikant.yaml").read_text()

    # Back to Flow: without the cache invalidation the pre-edit map (loop:refine) would redraw.
    page.click(".detailtabs button:has-text('flow')")
    _wait_drawn(page)
    page.wait_for_function("flow.cy.getElementById('loop:polish').length > 0", timeout=5000)
    assert page.evaluate("flow.cy.getElementById('loop:refine').empty()")


def test_edit_produced_handoffs_carry_their_state_text(page, fabrikant_home):
    """Round-6 review point 2: edit-produced hand-offs render their state semantics — a close keeps its
    state text and still carries the labels the step adds, instead of the bare item text a no-op label
    step would show."""
    (fabrikant_home / "projects" / "flowtest.fabrikant.yaml").write_text(
        EDIT_SPEC_YAML.replace("__ROOT__", str(fabrikant_home))
    )
    page.goto(page.url.split("#")[0] + "#/flow/flowtest")
    _wait_drawn(page)
    labels = page.evaluate("flow.cy.edges('[kind=\"handoff\"]').map((e) => e.data('label'))")
    # The closer -> archive edge aggregates both hand-off texts (the close itself and the label that
    # follows it); without the fix the label step rendered as just "PR" — indistinguishable from a no-op.
    assert any("PR closed +done" in label for label in labels), labels
    assert not any(label.strip() in ("PR", "issue") for label in labels), labels
