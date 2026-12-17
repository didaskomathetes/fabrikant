"""Browser tests (Playwright/Chromium) for the graph view (Cytoscape).

The graph view is a DRAFT editor: it renders from an in-memory working
copy of the spec (``graphDrafts``), not from the server payload. Adding/
changing/removing/reordering loops & steps changes only the draft (dry run)
and is written to the spec only via "💾 save". A node's details/editor
appear as a floating card (``#graphnode``) IN the graph.

Starts an isolated fabrikant HTTP server (its own FABRIKANT_HOME with a test spec)
and checks the interactive graph behavior:

- Toggle replaces the loop list with the graph (Cytoscape renders)
- has_loop edges carry the trigger label (e.g. "manual"/"cron")
- Ghost nodes "+ New Loop" / "+ New Step" are visible
- Right-click on a loop node opens the context menu (run/pause/edit)
- Click on a loop node drills down to its steps
- Drill-down: steps as a directed chain from the loop root (only the first step
  has an edge to the loop; ghost step at the CHAIN END)
- Click on the project node (in drill-down) goes back one level
- Click on a step node opens the floating card (details + edit)
- Per-node edit: change a step parameter / loop name / project description →
  save writes the spec, the graph renders the change
- Dry run: edits are NOT persisted until "save" is pressed
- discard resets the draft to the last saved state (incl. a pending
  loop rename)
- "✕ remove loop" removes a loop (dry run until save); saving happens
  via the save bar (visible with unsaved changes, as long as
  no card is open)
- `use:` template loops (no steps in the raw spec) do not block save,
  get no `steps: []`/`triggers: []` and show the inherited
  template steps read-only (no "+ New Step"); llm `temperature` stays a float
- `use:` template loops: with: parameters are editable in the loop card
  (fields from the template params block) → save writes `with:` to the spec
- Drill-down selects steps exactly by edge (`lint` ≠ `lint:x`)
- State buttons in the context menu close the menu
- Generated loops (`relay:` block → relay-dispatch/-session/-audit) appear
  read-only (`gloop`, steps as `tstep`), context menu without edit, save does not
  write them to the YAML; generated loops and template steps have read-only
  detail cards (right-click "ⓘ details" or click on the step)

The spec uses only manual/cron triggers (on_pr/on_issue would need a repo).
Runtime: ~10-20 s. Can be deselected with `-m "not browser"`.
"""

from __future__ import annotations

import pytest

from fabrikant import config, specs

pytestmark = pytest.mark.browser

# Two loops with one trigger each (manual + cron) → two has_loop edges with
# different labels/colors. lint has two steps (drill-down test).
SPEC_YAML = """\
name: uitest
root: __ROOT__
loops:
  lint:
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: "check", cmd: "echo lint"}
      - {type: shell, name: "fix", cmd: "echo fix"}
  cronloop:
    triggers:
      - {type: cron}
    steps:
      - {type: shell, name: "tick", cmd: "echo tick"}
"""


@pytest.fixture
def fabrikant_home(tmp_path, monkeypatch):
    """Isolated FABRIKANT_HOME with a test spec (does not touch real data)."""
    home = tmp_path / "fabrikant_home"
    (home / "projects").mkdir(parents=True)
    (home / "runs").mkdir(parents=True)
    (home / "state").mkdir(parents=True)
    (home / "projects" / "uitest.fabrikant.yaml").write_text(SPEC_YAML.replace("__ROOT__", str(home)))
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    monkeypatch.setattr(config, "STATE_DIR", home / "state")
    return home


@pytest.fixture
def page(fabrikant_home, live_server):
    """Chromium page on the UI (browser language pinned to de-DE, since the
    assertions expect German UI strings; i18n behavior is tested by
    test_i18n_browser.py)."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 800})
        pg.add_init_script("Object.defineProperty(navigator, 'language', {value: 'de-DE'});")
        pg.goto(live_server())
        pg.wait_for_selector("#projects .project")
        yield pg
        browser.close()


def _node_xy(page, node_id):
    """Rendered screen coordinates of a Cytoscape node (for mouse clicks)."""
    return page.evaluate(
        """(id) => {
            const el = document.querySelector('#graphcanvas');
            if (!el || !el._cy) return null;
            const n = el._cy.nodes('[id="' + id + '"]');
            if (n.length === 0) return null;
            const pos = n.renderedPosition();
            const r = el.getBoundingClientRect();
            return { x: r.left + pos.x, y: r.top + pos.y };
        }""",
        node_id,
    )


def _cy(page):
    """Short form: Cytoscape instance of the graph canvas (null-safe)."""
    return "document.querySelector('#graphcanvas')._cy"


def _open_graph(page):
    """Select the project and open the graph view (toggle)."""
    page.click("#projects .project")
    page.wait_for_selector("#detail .loop")
    page.click("button:has-text('graph')")
    page.wait_for_function("document.querySelector('#graphcanvas')._cy !== null", timeout=5000)
    # Wait for the breadthfirst layout until the nodes are at their final position.
    page.wait_for_timeout(800)


def _click_node(page, node_id):
    """Left-click on a node (by rendered position)."""
    xy = _node_xy(page, node_id)
    assert xy is not None, f"node {node_id} must be rendered"
    page.mouse.click(xy["x"], xy["y"])


def _rightclick_node(page, node_id):
    """Right-click on a node (by rendered position)."""
    xy = _node_xy(page, node_id)
    assert xy is not None, f"node {node_id} must be rendered"
    page.mouse.click(xy["x"], xy["y"], button="right")


def _open_card(page, node_id):
    """Right-click on a node → "✎ edit" → wait for the floating card."""
    _rightclick_node(page, node_id)
    page.wait_for_function("!document.querySelector('#graphctx').classList.contains('hidden')", timeout=3000)
    page.click("#graphctx button:has-text('bearbeiten')")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)


def _wait_graph_settled(page, node_id):
    """Wait until the graph shows the node and the breadthfirst layout
    has settled (~500 ms animation). Without the wait, a
    mouse click would land on a stale (animation) position."""
    page.wait_for_function(
        f"() => {{ const el = document.querySelector('#graphcanvas');"
        f" return el && el._cy && el._cy.nodes('[id=\"{node_id}\"]').length === 1; }}",
        timeout=5000,
    )
    page.wait_for_timeout(800)


def _drill_into_lint(page):
    """Drill down to the steps of the lint loop (click on the loop node)."""
    _click_node(page, "loop:uitest:lint")
    page.wait_for_function(
        f"() => {_cy(page)}.nodes().some(n => n.data('kind') === 'step')",
        timeout=5000,
    )


def test_graph_toggle_renders_cytoscape(page):
    """The toggle replaces the loop list with the graph (Cytoscape renders)."""
    _open_graph(page)
    assert page.evaluate("state.graphOpen") == "uitest"
    # Top level: project + both loops + ghost node "+ New Loop".
    kinds = page.evaluate(f"() => {_cy(page)}.nodes().map(n => n.data('kind'))")
    assert sorted(kinds) == ["ghost", "loop", "loop", "project"]


def test_graph_has_loop_edges_carry_trigger_label(page):
    """has_loop edges carry the loop's trigger label (in the computed style)."""
    _open_graph(page)
    labels = page.evaluate(
        f"() => {_cy(page)}.edges().filter(e => e.data('kind') === 'has_loop').map(e => e.style('label'))"
    )
    assert sorted(labels) == ["cron", "manuell"]


def test_graph_ghost_nodes_visible(page):
    """Ghost nodes for adding are visible: "+ New Loop" (top) and
    "+ New Step" (drill-down)."""
    _open_graph(page)
    assert page.evaluate(f"() => {_cy(page)}.nodes('[id=\"ghost:loop\"]').length") == 1
    _drill_into_lint(page)
    assert page.evaluate(f"() => {_cy(page)}.nodes('[id=\"ghost:step\"]').length") == 1


def test_graph_rightclick_loop_opens_context_menu(page):
    """Right-click on a loop node opens the context menu with the
    loop-card actions (run/pause/edit)."""
    _open_graph(page)
    _rightclick_node(page, "loop:uitest:lint")
    page.wait_for_function("!document.querySelector('#graphctx').classList.contains('hidden')", timeout=3000)
    menu = page.locator("#graphctx")
    assert menu.locator("button:has-text('starten')").count() == 1
    assert menu.locator("button:has-text('pausieren')").count() == 1
    assert menu.locator("button:has-text('bearbeiten')").count() == 1


def test_graph_drilldown_and_back(page):
    """Click on a loop node drills down to its steps; click on the
    project node (which stays visible in drill-down) goes back one level."""
    _open_graph(page)
    _click_node(page, "loop:uitest:lint")
    page.wait_for_function(
        f"() => {_cy(page)}.nodes().some(n => n.data('kind') === 'step')",
        timeout=5000,
    )
    # Drill-down: project + loop + the two steps of lint + ghost step.
    ids = page.evaluate(f"() => {_cy(page)}.nodes().map(n => n.data('id'))")
    assert "proj:uitest" in ids
    assert "loop:uitest:lint" in ids
    assert "step:uitest:lint:0" in ids
    assert "step:uitest:lint:1" in ids
    assert "ghost:step" in ids
    # Back: click the project node.
    _click_node(page, "proj:uitest")
    page.wait_for_function(
        f"() => !{_cy(page)}.nodes().some(n => n.data('kind') === 'step')",
        timeout=5000,
    )
    kinds = page.evaluate(f"() => {_cy(page)}.nodes().map(n => n.data('kind'))")
    assert sorted(kinds) == ["ghost", "loop", "loop", "project"]


def test_graph_drilldown_steps_form_directed_chain(page):
    """Drill-down: steps form a directed chain from the loop root — only the
    FIRST step has an edge to the loop (has_step), the rest follow via
    next_step; the ghost step hangs at the CHAIN END, not on the loop."""
    _open_graph(page)
    _drill_into_lint(page)
    edges = page.evaluate(f"() => {_cy(page)}.edges().map(e => [e.data('kind'), e.data('source'), e.data('target')])")
    # Exactly one has_step edge: loop → first step (no star onto all steps).
    assert [e for e in edges if e[0] == "has_step"] == [
        ["has_step", "loop:uitest:lint", "step:uitest:lint:0"],
    ]
    # Chain: s0 → s1 via next_step (no direct loop → s1 edge).
    assert [e for e in edges if e[0] == "next_step"] == [
        ["next_step", "step:uitest:lint:0", "step:uitest:lint:1"],
    ]
    # Ghost step hangs at the CHAIN END (last step), not on the loop.
    assert [e for e in edges if e[0] == "ghost_edge"] == [
        ["ghost_edge", "step:uitest:lint:1", "ghost:step"],
    ]


def test_graph_step_click_opens_card(page):
    """Click on a step node opens the floating card (#graphnode) with
    the step's details/parameters (no bottom panel, no in-place label)."""
    _open_graph(page)
    _drill_into_lint(page)
    _click_node(page, "step:uitest:lint:0")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    # The card shows the step (name + type + cmd field).
    assert page.locator("#graphnode input[data-ge='name']").input_value() == "check"
    cmd = page.locator("#graphnode textarea[data-ge='cmd']")
    assert cmd.count() == 1
    assert cmd.input_value() == "echo lint"


def test_graph_step_rightclick_opens_context_menu(page):
    """Right-click on a step node opens the context menu with edit
    (floating card for the step)."""
    _open_graph(page)
    _drill_into_lint(page)
    _rightclick_node(page, "step:uitest:lint:0")
    page.wait_for_function("!document.querySelector('#graphctx').classList.contains('hidden')", timeout=3000)
    menu = page.locator("#graphctx")
    assert menu.locator("button:has-text('bearbeiten')").count() == 1


def test_graph_edit_step_param_change_saves(page, fabrikant_home):
    """Per-node edit: open the step card, change a parameter (cmd) → save writes
    the spec; the other step is preserved."""
    _open_graph(page)
    _drill_into_lint(page)
    _click_node(page, "step:uitest:lint:0")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    page.locator("#graphnode textarea[data-ge='cmd']").fill("echo lint v2")
    page.click("#graphnode button:has-text('speichern')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert "echo lint v2" in text
    assert "echo fix" in text  # the other step is preserved


def test_graph_edit_loop_rename_saves_and_rerenders(page, fabrikant_home):
    """Loop card: rename the loop → save: the file is written, the graph renders
    the change; the other loop is preserved."""
    _open_graph(page)
    _open_card(page, "loop:uitest:lint")
    page.fill("#graphnode input[data-gn='name']", "lint2")
    page.click("#graphnode button:has-text('speichern')")
    # Save finished: the card closes (PUT + re-render done).
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    _wait_graph_settled(page, "loop:uitest:lint2")
    ids = page.evaluate(f"() => {_cy(page)}.nodes().map(n => n.data('id'))")
    assert "loop:uitest:lint" not in ids
    assert "loop:uitest:cronloop" in ids  # the other loops are preserved
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert "lint2:" in text
    assert "cronloop:" in text


def test_graph_edit_project_description(page, fabrikant_home):
    """Project card: description is written to the spec file."""
    _open_graph(page)
    _click_node(page, "proj:uitest")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    page.fill("#graphnode input[data-gn='description']", "new description")
    page.click("#graphnode button:has-text('speichern')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert "description: new description" in text


def test_graph_ghost_loop_adds_node_dryrun(page, fabrikant_home):
    """Ghost node "+ New Loop" adds a loop to the draft (dry run) —
    the file stays unchanged until "save" is pressed."""
    _open_graph(page)
    _click_node(page, "ghost:loop")
    # The draft has the new loop; the card is open.
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    assert page.evaluate("() => Object.keys(graphDrafts['uitest'].loops).includes('new-loop')") is True
    # Dry run: file not yet changed.
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert "new-loop" not in text
    # Save → file is written.
    page.click("#graphnode button:has-text('speichern')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert "new-loop:" in text


def test_graph_ghost_step_adds_node_dryrun(page, fabrikant_home):
    """Ghost node "+ New Step" (drill-down) appends a step — dry run until save."""
    _open_graph(page)
    _drill_into_lint(page)
    _click_node(page, "ghost:step")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    # Draft: lint now has three steps.
    assert page.evaluate("() => graphDrafts['uitest'].loops.lint.steps.length") == 3
    # Dry run: file not yet changed (lint has two steps in the file).
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert text.count("type: shell") == 3  # check, fix, tick — no new-step
    # Save → file is written (lint now has three steps).
    page.click("#graphnode button:has-text('speichern')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert "new-step" in text


def test_graph_dryrun_edit_not_persisted_until_save(page, fabrikant_home):
    """Dry run: a field change in the card is NOT persisted until "save"."""
    _open_graph(page)
    _drill_into_lint(page)
    _click_node(page, "step:uitest:lint:1")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    page.locator("#graphnode textarea[data-ge='cmd']").fill("echo fix CHANGED")
    # Not saved yet: the file shows the old value.
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert "echo fix CHANGED" not in text
    assert "echo fix" in text
    # Save → file is updated.
    page.click("#graphnode button:has-text('speichern')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert "echo fix CHANGED" in text


def test_graph_discard_reverts_changes(page):
    """discard resets the draft to the last saved state (the card shows
    the original value again)."""
    _open_graph(page)
    _drill_into_lint(page)
    _click_node(page, "step:uitest:lint:0")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    page.locator("#graphnode textarea[data-ge='cmd']").fill("echo lint DISCARDED")
    page.click("#graphnode button:has-text('verwerfen')")
    # The card re-renders the draft → original value.
    page.wait_for_function(
        "() => document.querySelector('#graphnode textarea[data-ge=\"cmd\"]').value === 'echo lint'",
        timeout=3000,
    )
    assert page.locator("#graphnode textarea[data-ge='cmd']").input_value() == "echo lint"


def test_graph_discard_resets_pending_rename(page):
    """discard also discards a pending loop rename: after discard the name field
    shows the original name again (and the next save does not rename)."""
    _open_graph(page)
    _open_card(page, "loop:uitest:lint")
    page.fill("#graphnode input[data-gn='name']", "renamed")
    page.click("#graphnode button:has-text('verwerfen')")
    page.wait_for_function(
        "() => document.querySelector('#graphnode input[data-gn=\"name\"]').value === 'lint'",
        timeout=3000,
    )
    assert page.locator("#graphnode input[data-gn='name']").input_value() == "lint"
    assert page.evaluate("() => graphSel.name") is None  # rename discarded


def test_graph_remove_loop_dryrun_and_save(page, fabrikant_home):
    """'✕ remove loop' removes the loop from the draft (dry run); only save
    writes the removal to the spec file."""
    _open_graph(page)
    _open_card(page, "loop:uitest:cronloop")
    page.click("#graphnode button:has-text('Loop entfernen')")
    # The card closes; the loop is gone from the draft.
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    assert page.evaluate("() => Object.keys(graphDrafts['uitest'].loops)") == ["lint"]
    # Dry run: file still unchanged.
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert "cronloop:" in text
    # Card is closed → save via the save bar (without it there would be no
    # visible save button left) → loop is removed from the file.
    page.wait_for_selector("#graphbar:not(.hidden)", timeout=3000)
    page.click("#graphbar button:has-text('speichern')")
    page.wait_for_selector("#graphbar.hidden", state="attached", timeout=5000)
    text = (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    assert "cronloop:" not in text
    assert "lint:" in text  # the other loop is preserved


def test_graph_save_bar_follows_dirty_state(page, fabrikant_home):
    """Save bar: hidden without changes and with an open card, visible
    after an edit with a closed card; discard on it restores the draft."""
    _open_graph(page)
    assert page.locator("#graphbar").get_attribute("class") == "graphbar hidden"
    _open_card(page, "loop:uitest:cronloop")
    page.click("#graphnode button:has-text('Loop entfernen')")
    page.wait_for_selector("#graphbar:not(.hidden)", timeout=3000)
    # An open card (with its own save/discard) hides the bar — no
    # overlap; closing the card shows it again.
    _open_card(page, "loop:uitest:lint")
    page.wait_for_selector("#graphbar.hidden", state="attached", timeout=3000)
    page.click("#graphnode button[title='schließen']")
    page.wait_for_selector("#graphbar:not(.hidden)", timeout=3000)
    page.click("#graphbar button:has-text('verwerfen')")
    page.wait_for_selector("#graphbar.hidden", state="attached", timeout=3000)
    assert sorted(page.evaluate("() => Object.keys(graphDrafts['uitest'].loops)")) == ["cronloop", "lint"]
    assert "cronloop:" in (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()


def _add_template_loop(fabrikant_home):
    """Append template `base` (cron trigger + 2 steps) + loop `templ` with `use: base`
    without its own triggers/steps to the test spec."""
    spec_file = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    tpl_dir = fabrikant_home / "projects" / "templates"
    tpl_dir.mkdir()
    (tpl_dir / "base.loop.yaml").write_text(
        "params: {}\nloop:\n  triggers:\n    - {type: cron}\n  steps:\n"
        '    - {type: shell, name: tpl-a, cmd: "echo a"}\n'
        '    - {type: shell, name: tpl-b, cmd: "echo b"}\n'
    )
    spec_file.write_text(spec_file.read_text() + "  templ:\n    use: base\n    description: old\n")
    return spec_file


def test_graph_use_loop_does_not_block_save(page, fabrikant_home):
    """A `use:` template loop (no steps in the raw spec) does not block
    save — the client validation 'at least one step' does not apply to
    template loops, and the loop survives save unchanged."""
    spec_file = _add_template_loop(fabrikant_home)
    _open_graph(page)
    # Project card: change description → save (would fail on the
    # templ loop's step validation without the fix).
    _click_node(page, "proj:uitest")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    page.fill("#graphnode input[data-gn='description']", "with template loop")
    page.click("#graphnode button:has-text('speichern')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    text = spec_file.read_text()
    assert "description: with template loop" in text
    assert "use: base" in text  # template loop is preserved


def test_graph_use_loop_edit_keeps_template_steps(page, fabrikant_home):
    """Loop card of a `use:` loop: no "+ step", inherited steps only as a hint;
    change description → save writes NO `steps: []`/`triggers: []` (that
    would overwrite the template steps/triggers)."""
    spec_file = _add_template_loop(fabrikant_home)
    _open_graph(page)
    _open_card(page, "loop:uitest:templ")
    card = page.locator("#graphnode")
    assert card.locator("button:has-text('+ neuer Step')").count() == 0
    assert "tpl-a, tpl-b" in card.inner_text()
    page.fill("#graphnode input[data-gn='description']", "new")
    page.click("#graphnode button:has-text('speichern')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    templ = spec_file.read_text().split("  templ:")[1]
    assert "description: new" in templ
    assert "steps" not in templ and "triggers" not in templ
    loop = specs.load_spec(spec_file)["loops"]["templ"]
    assert [s["name"] for s in loop["steps"]] == ["tpl-a", "tpl-b"]
    assert loop["triggers"] == [{"type": "cron"}]


def test_graph_use_loop_with_editor_saves(page, fabrikant_home):
    """Loop card of a `use:` loop: template parameters (with:) are editable —
    fields from the template params block (default + required field), save writes
    the with: value to the spec."""
    spec_file = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    tpl_dir = fabrikant_home / "projects" / "templates"
    tpl_dir.mkdir()
    (tpl_dir / "dev.loop.yaml").write_text(
        "params:\n"
        '  issue_label: "ready"\n'
        "  branch: null\n"
        "loop:\n"
        "  triggers:\n"
        "    - {type: cron}\n"
        "  steps:\n"
        '    - {type: shell, name: d1, cmd: "echo d"}\n'
    )
    # branch is a required field (null default) → the spec needs a with: (otherwise
    # a broken spec, save blocked).
    spec_file.write_text(spec_file.read_text() + "  devloop:\n    use: dev\n    with:\n      branch: main\n")
    _open_graph(page)
    _open_card(page, "loop:uitest:devloop")
    card = page.locator("#graphnode")
    # with: fields are loaded asynchronously from the template params block.
    page.wait_for_function("document.querySelector('#graphnode input[data-gw=\"issue_label\"]') !== null", timeout=5000)
    assert card.locator("input[data-gw='issue_label']").input_value() == "ready"  # template default
    assert card.locator("input[data-gw='branch']").input_value() == "main"  # from with:
    card.locator("input[data-gw='issue_label']").fill("in progress")
    page.click("#graphnode button:has-text('speichern')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    text = spec_file.read_text()
    assert "issue_label: in progress" in text
    assert "branch: main" in text
    assert "use: dev" in text  # template loop is preserved


def test_graph_use_loop_drilldown_shows_inherited_steps(page, fabrikant_home):
    """Drill-down into a `use:` loop shows the template steps read-only
    (`tstep`) and no "+ New Step" ghost; edge label = template trigger."""
    _add_template_loop(fabrikant_home)
    _open_graph(page)
    label = page.evaluate(f"{_cy(page)}.edges('[target=\"loop:uitest:templ\"]').data('label')")
    assert label == "cron"
    _click_node(page, "loop:uitest:templ")
    page.wait_for_function(f"() => {_cy(page)}.nodes('[kind=\"tstep\"]').length === 2", timeout=5000)
    assert page.evaluate(f"{_cy(page)}.nodes('[id=\"ghost:step\"]').length") == 0


def test_graph_use_loop_insert_shows_all_inherited_steps(page, fabrikant_home):
    """Drill-down into a `use:` loop with `insert:` shows ALL expanded
    template steps as a chain from the loop root — including the FIRST (not only the
    ones after the insert)."""
    spec_file = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    tpl_dir = fabrikant_home / "projects" / "templates"
    tpl_dir.mkdir()
    (tpl_dir / "chain.loop.yaml").write_text(
        "params: {}\nloop:\n  triggers:\n    - {type: cron}\n  steps:\n"
        '    - {type: shell, name: first, cmd: "echo 1"}\n'
        '    - {type: shell, name: second, cmd: "echo 2"}\n'
        '    - {type: shell, name: third, cmd: "echo 3"}\n'
    )
    spec_file.write_text(
        spec_file.read_text()
        + "  chained:\n    use: chain\n"
        + "    insert:\n      - after: second\n        steps:\n"
        + '          - {type: shell, name: inserted, cmd: "echo x"}\n'
    )
    _open_graph(page)
    _click_node(page, "loop:uitest:chained")
    # 4 steps: first, second, inserted, third — the FIRST (first) must be present.
    page.wait_for_function(f"() => {_cy(page)}.nodes('[kind=\"tstep\"]').length === 4", timeout=5000)
    ids = page.evaluate(f"{_cy(page)}.nodes('[kind=\"tstep\"]').map(n => n.id())")
    assert sorted(ids) == [
        "tstep:uitest:chained:0",
        "tstep:uitest:chained:1",
        "tstep:uitest:chained:2",
        "tstep:uitest:chained:3",
    ]
    # Chain from the loop root: only the first step has an edge to the loop.
    edges = page.evaluate(f"() => {_cy(page)}.edges().map(e => [e.data('kind'), e.data('source'), e.data('target')])")
    assert [e for e in edges if e[0] == "has_step"] == [
        ["has_step", "loop:uitest:chained", "tstep:uitest:chained:0"],
    ]


def test_graph_drilldown_selects_exact_loop_steps(page, fabrikant_home):
    """Drill-down on `lint` does not drag along the steps of `lint:x`
    (children by edges — has_step + next_step chain — not by ID prefix)."""
    spec_file = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    spec_file.write_text(
        spec_file.read_text()
        + '  "lint:x":\n    triggers:\n      - {type: manual}\n'
        + '    steps:\n      - {type: shell, name: "other", cmd: "echo x"}\n'
    )
    _open_graph(page)
    _drill_into_lint(page)
    ids = page.evaluate(f"{_cy(page)}.nodes('[kind=\"step\"]').map(n => n.id())")
    assert sorted(ids) == ["step:uitest:lint:0", "step:uitest:lint:1"]


def test_graph_ctx_state_button_closes_menu(page):
    """State buttons in the context menu close it (explicit `before` hook
    of stateButtons instead of markup patching)."""
    _open_graph(page)
    _rightclick_node(page, "loop:uitest:lint")
    page.wait_for_function("!document.querySelector('#graphctx').classList.contains('hidden')", timeout=3000)
    page.on("dialog", lambda d: d.accept(""))  # auto-resume prompt: empty = unlimited
    page.click("#graphctx button:has-text('pausieren')")
    page.wait_for_function("document.querySelector('#graphctx').classList.contains('hidden')", timeout=3000)


def test_graph_llm_temperature_keeps_float(page, fabrikant_home):
    """The llm step's `temperature` is a float — editing must not truncate it
    to an integer (0.7 → 0)."""
    spec_file = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    spec_file.write_text(
        spec_file.read_text().replace(
            '      - {type: shell, name: "fix", cmd: "echo fix"}',
            '      - {type: shell, name: "fix", cmd: "echo fix"}\n'
            '      - {type: llm, name: "ask", prompt: "hi", temperature: 0.7}',
        )
    )
    _open_graph(page)
    _drill_into_lint(page)
    _click_node(page, "step:uitest:lint:2")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    # The field shows the float value (not 0).
    assert page.locator("#graphnode input[data-ge='temperature']").input_value() == "0.7"
    # Change → save: the file gets the float value.
    page.locator("#graphnode input[data-ge='temperature']").fill("0.3")
    page.click("#graphnode button:has-text('speichern')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    text = spec_file.read_text()
    assert "temperature: 0.3" in text


def test_graph_card_fits_and_is_resizable(page):
    """Card layout: form fields do not burst the card (no
    horizontal scrolling, labels not cut off); the card is resizable
    via CSS resize."""
    _open_graph(page)
    _open_card(page, "loop:uitest:lint")  # loop card with nested step cards
    dims = page.evaluate(
        """() => { const b = document.querySelector('#graphnode .graphnode-body');
                   return [b.scrollWidth, b.clientWidth]; }"""
    )
    assert dims[0] <= dims[1], f"card overflows horizontally: {dims}"
    assert page.evaluate("getComputedStyle(document.querySelector('#graphnode')).resize") == "both"


def _add_relay_block(fabrikant_home):
    """Extend the spec with a `relay:` block (generates three loops on expansion)."""
    spec_file = fabrikant_home / "projects" / "uitest.fabrikant.yaml"
    spec_file.write_text(
        spec_file.read_text().replace(
            "loops:\n", "github: o/r\nrelay:\n  allowed: [me]\n  bot_login: my-builder-app\nloops:\n", 1
        )
    )
    return spec_file


RELAY_LOOPS = ("relay-dispatch", "relay-session", "relay-audit")


def test_graph_shows_generated_relay_loops_readonly(page, fabrikant_home):
    """Loops from the `relay:` block are in no raw spec — the graph shows
    them anyway (dashed, read-only) with trigger label and drill-down."""
    _add_relay_block(fabrikant_home)
    _open_graph(page)
    gl = page.evaluate(f"() => {_cy(page)}.nodes('[kind=\"gloop\"]').map(n => n.data('label')).sort()")
    assert gl == sorted(RELAY_LOOPS)
    label = page.evaluate(f"{_cy(page)}.edges('[target=\"loop:uitest:relay-dispatch\"]').data('label')")
    assert label == "cron"
    _click_node(page, "loop:uitest:relay-session")
    page.wait_for_function(f"() => {_cy(page)}.nodes('[kind=\"tstep\"]').length > 0", timeout=5000)
    assert page.evaluate(f"{_cy(page)}.nodes('[id=\"ghost:step\"]').length") == 0
    assert page.evaluate(f"{_cy(page)}.nodes('[kind=\"step\"]').length") == 0


def test_graph_generated_loop_context_menu_has_no_edit(page, fabrikant_home):
    """Right-click on a generated loop: run + pause, but no edit
    (the source is the YAML's `relay:` block)."""
    _add_relay_block(fabrikant_home)
    _open_graph(page)
    _rightclick_node(page, "loop:uitest:relay-dispatch")
    page.wait_for_function("!document.querySelector('#graphctx').classList.contains('hidden')", timeout=3000)
    menu = page.locator("#graphctx")
    assert menu.locator("button:has-text('starten')").count() == 1
    assert menu.locator("button:has-text('pausieren')").count() == 1
    assert menu.locator("button:has-text('bearbeiten')").count() == 0


def test_graph_save_does_not_write_generated_loops(page, fabrikant_home):
    """Save with generated loops in the graph: the YAML keeps the `relay:` block and
    gets no relay-* loops (they stay generated)."""
    spec_file = _add_relay_block(fabrikant_home)
    _open_graph(page)
    _click_node(page, "proj:uitest")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    page.fill("#graphnode input[data-gn='description']", "with relay")
    page.click("#graphnode button:has-text('speichern')")
    page.wait_for_function("document.querySelector('#graphnode').classList.contains('hidden')", timeout=5000)
    raw = specs.load_spec_raw(spec_file)
    assert raw["description"] == "with relay"
    assert raw["relay"]["bot_login"] == "my-builder-app"
    assert not set(RELAY_LOOPS) & set(raw["loops"])
    assert set(RELAY_LOOPS) <= set(specs.load_spec(spec_file)["loops"])


def test_graph_generated_loop_details_card(page, fabrikant_home):
    """Right-click on a generated loop → "ⓘ details": read-only card with
    origin, triggers and steps — without input fields and without save."""
    _add_relay_block(fabrikant_home)
    _open_graph(page)
    _rightclick_node(page, "loop:uitest:relay-dispatch")
    page.wait_for_function("!document.querySelector('#graphctx').classList.contains('hidden')", timeout=3000)
    page.click("#graphctx button:has-text('Details')")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    card = page.locator("#graphnode")
    text = card.inner_text()
    assert "relay-dispatch" in text and "read-only" in text and "relay:" in text
    assert "cron" in text
    assert card.locator("input, select, textarea").count() == 0
    assert card.locator("button:has-text('speichern')").count() == 0


def test_graph_generated_step_click_opens_readonly_card(page, fabrikant_home):
    """Click on a step of a generated loop opens its details read-only
    (type + all parameters, e.g. the session agent's prompt_file)."""
    _add_relay_block(fabrikant_home)
    _open_graph(page)
    _click_node(page, "loop:uitest:relay-session")
    page.wait_for_function(f"() => {_cy(page)}.nodes('[kind=\"tstep\"]').length > 0", timeout=5000)
    _wait_graph_settled(page, "tstep:uitest:relay-session:0")
    labels = page.evaluate(f"() => {_cy(page)}.nodes('[kind=\"tstep\"]').map(n => n.id())")
    agent_id = next(i for i in labels if page.evaluate(f"{_cy(page)}.getElementById('{i}').data('label')") == "session")
    _click_node(page, agent_id)
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    card = page.locator("#graphnode")
    text = card.inner_text()
    assert "read-only" in text and "agent" in text and "prompt_file" in text
    assert card.locator("input, select, textarea").count() == 0


def test_graph_template_step_click_opens_readonly_card(page, fabrikant_home):
    """Inherited template steps (`use:`) also get the read-only detail card."""
    _add_template_loop(fabrikant_home)
    _open_graph(page)
    _click_node(page, "loop:uitest:templ")
    page.wait_for_function(f"() => {_cy(page)}.nodes('[kind=\"tstep\"]').length === 2", timeout=5000)
    _wait_graph_settled(page, "tstep:uitest:templ:0")
    _click_node(page, "tstep:uitest:templ:0")
    page.wait_for_function("!document.querySelector('#graphnode').classList.contains('hidden')", timeout=3000)
    text = page.locator("#graphnode").inner_text()
    assert "tpl-a" in text and "vom Template" in text and "echo a" in text


_CARD_OPEN = "!document.querySelector('#graphnode').classList.contains('hidden')"
_CARD_CLOSED = "document.querySelector('#graphnode').classList.contains('hidden')"


def _open_step_card(page, index=0):
    """Drill into lint and open the card of one of its steps (click)."""
    _open_graph(page)
    _drill_into_lint(page)
    _wait_graph_settled(page, f"step:uitest:lint:{index}")
    _click_node(page, f"step:uitest:lint:{index}")
    page.wait_for_function(_CARD_OPEN, timeout=3000)


def test_graph_card_keyboard_focus_and_escape(page):
    """The card takes the focus on open (first field, keyboard users type right away); Esc closes it."""
    _open_step_card(page)
    assert page.evaluate("document.activeElement.id") == "ge-step-0-type"
    page.keyboard.press("Escape")
    page.wait_for_function(_CARD_CLOSED, timeout=3000)
    assert page.evaluate("graphSel") is None


def test_graph_card_escape_closes_context_menu_first(page):
    """Esc with an open context menu closes only the menu; the card stays open."""
    _open_step_card(page)
    _rightclick_node(page, "step:uitest:lint:0")  # the card sits next to its node, never on it
    page.wait_for_selector("#graphctx:not(.hidden)")
    page.keyboard.press("Escape")
    page.wait_for_selector("#graphctx.hidden", state="attached")
    assert page.evaluate(_CARD_OPEN)


def test_graph_card_ctrl_enter_saves(page, fabrikant_home):
    """Ctrl+Enter in a card field saves the draft (like the save button)."""
    _open_step_card(page)
    cmd = page.locator("#graphnode textarea[data-ge='cmd']")
    cmd.fill("echo via keyboard")
    cmd.press("Control+Enter")
    page.wait_for_function(_CARD_CLOSED, timeout=5000)
    assert "echo via keyboard" in (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()


def test_graph_card_save_enabled_only_with_changes(page):
    """save/discard in the card are disabled until something changed; a pending loop rename counts."""
    _open_graph(page)
    _open_card(page, "loop:uitest:lint")
    save = page.locator("#graphnode [data-act='graph-save']")
    assert save.is_disabled()
    assert page.locator("#graphnode [data-act='graph-discard']").is_disabled()
    page.fill("#graphnode input[data-gn='name']", "lint-renamed")
    assert save.is_enabled()
    assert "ungespeichert" in page.inner_text("#graphnode-dirty")


def test_graph_card_invalid_json_is_marked_and_blocks_save(page, fabrikant_home):
    """Invalid JSON in a field: the field is marked (aria-invalid) with the message; save refuses (the draft could
    not take the value) instead of silently writing the old one; fixing the field clears the mark."""
    _open_step_card(page)
    env = page.locator("#graphnode textarea[data-ge='env']")
    env.fill("{broken")
    assert env.get_attribute("aria-invalid") == "true"
    assert "env" in page.inner_text("#graphnode-err")
    page.click("#graphnode [data-act='graph-save']")
    page.wait_for_timeout(300)
    assert page.evaluate(_CARD_OPEN), "save must not go through with an invalid field"
    assert page.evaluate("document.activeElement.dataset.ge") == "env"
    assert "broken" not in (fabrikant_home / "projects" / "uitest.fabrikant.yaml").read_text()
    env.fill('{"A": "1"}')
    assert env.get_attribute("aria-invalid") is None
    assert page.inner_text("#graphnode-err") == ""


def test_graph_loop_card_rename_to_taken_name_is_marked(page):
    """Loop card: renaming to the name of another loop is flagged right away."""
    _open_graph(page)
    _open_card(page, "loop:uitest:lint")
    page.fill("#graphnode input[data-gn='name']", "cronloop")
    assert page.get_attribute("#graphnode input[data-gn='name']", "aria-invalid") == "true"
    assert "cronloop" in page.inner_text("#graphnode-err")


def test_graph_card_type_switch_keeps_focus(page):
    """Switching a step's type re-renders the card (other fields) but keeps the focus on the type select."""
    _open_step_card(page)
    page.select_option("#graphnode select[data-ge='type']", "llm")
    page.wait_for_selector("#graphnode textarea[data-ge='prompt']")
    assert page.evaluate("document.activeElement.id") == "ge-step-0-type"


def test_graph_card_does_not_cover_its_node(page):
    """The card is placed next to its node (not over it) and stays inside the canvas."""
    _open_step_card(page, 1)
    boxes = page.evaluate(
        """() => { const cy = document.querySelector('#graphcanvas')._cy;
                   const bb = cy.getElementById('step:uitest:lint:1').renderedBoundingBox();
                   const c = document.querySelector('#graphnode'); const v = document.querySelector('#graphview');
                   return { node: bb, card: { x1: c.offsetLeft, y1: c.offsetTop,
                            x2: c.offsetLeft + c.offsetWidth, y2: c.offsetTop + c.offsetHeight },
                            w: v.clientWidth, h: v.clientHeight }; }"""
    )
    node, card = boxes["node"], boxes["card"]
    overlap = (
        node["x1"] < card["x2"] and card["x1"] < node["x2"] and node["y1"] < card["y2"] and card["y1"] < node["y2"]
    )
    assert not overlap, boxes
    assert card["x1"] >= 0 and card["y1"] >= 0 and card["x2"] <= boxes["w"] and card["y2"] <= boxes["h"]


def test_graph_loop_card_step_rows_expand(page):
    """Loop card: step rows start collapsed (a long chain stays scannable); the toggle shows the step's fields,
    and the expanded state survives a re-render (+ trigger)."""
    _open_graph(page)
    _open_card(page, "loop:uitest:lint")
    card = page.locator("#graphnode")
    assert card.locator("textarea[data-ge='cmd']").count() == 0
    card.locator("[data-act='step-toggle'][data-idx='1']").click()
    assert card.locator("textarea[data-ge='cmd']").input_value() == "echo fix"
    assert card.locator("[data-act='step-toggle'][data-idx='1']").get_attribute("aria-expanded") == "true"
    card.locator("[data-act='card-add-trigger']").click()
    assert card.locator(".ge-trig").count() == 2
    assert card.locator("textarea[data-ge='cmd']").count() == 1


def test_graph_card_header_shows_kind(page):
    """The card header names the node kind (badge) and colors the card after it; read-only cards are marked."""
    _open_step_card(page)
    assert page.inner_text("#graphnode .gn-kind").lower() == "step"
    assert page.get_attribute("#graphnode", "data-kind") == "step"
    assert "readonly" not in page.get_attribute("#graphnode", "class")
