"""Browser tests (Playwright/Chromium) for the fabrikant UI.

Starts an isolated fabrikant HTTP server (its own FABRIKANT_HOME with a test spec +
fake run) and checks the interactive UI behaviors repaired in recent iterations:

- project detail view is scrollable (not "blocked" by the chat panel)
- chat panel does not cover detail content (content scrolls beyond it)
- run panel is a modal above the chat (z-index)
- run log is scrollable
- loops are clickable → spec expands
- accordion: only one loop spec open at a time
- spec views (raw YAML + loop spec) have working scrollbars

Runtime: ~10-20 s (browser start + interaction). Can be deselected with `-m "not browser"`
if no Chromium is installed.
"""

from __future__ import annotations

import json
import threading

import pytest
from helpers import put_run, stored_run

from fabrikant import config

pytestmark = pytest.mark.browser

# Test project: 4 loops (enough content for the detail view to overflow at a small
# viewport height) + one loop with many steps (for the loop-spec scroll test).
SPEC_YAML = """\
name: uitest
description: "UI browser test project"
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
  test:
    description: "Test loop"
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: "run-tests", cmd: "echo test", timeout: 60}
  develop:
    description: "Develop loop"
    triggers:
      - {type: manual}
    steps:
      - {type: git, name: "prepare", action: "prepare"}
      - {type: agent, name: "changes", backend: "opencode", prompt_file: "p.md", timeout: 3600}
      - {type: shell, name: "checks", cmd: "echo checks", timeout: 1800}
      - {type: pr, name: "pr", base: "main", title: "t", approval: true}
  big:
    description: "Loop with many steps (for scroll test)"
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: "s01", cmd: "echo 1"}
      - {type: shell, name: "s02", cmd: "echo 2"}
      - {type: shell, name: "s03", cmd: "echo 3"}
      - {type: shell, name: "s04", cmd: "echo 4"}
      - {type: shell, name: "s05", cmd: "echo 5"}
      - {type: shell, name: "s06", cmd: "echo 6"}
      - {type: shell, name: "s07", cmd: "echo 7"}
      - {type: shell, name: "s08", cmd: "echo 8"}
      - {type: shell, name: "s09", cmd: "echo 9"}
      - {type: shell, name: "s10", cmd: "echo 10"}
      - {type: shell, name: "s11", cmd: "echo 11"}
      - {type: shell, name: "s12", cmd: "echo 12"}
      - {type: shell, name: "s13", cmd: "echo 13"}
      - {type: shell, name: "s14", cmd: "echo 14"}
      - {type: shell, name: "s15", cmd: "echo 15"}
      - {type: shell, name: "s16", cmd: "echo 16"}
      - {type: shell, name: "s17", cmd: "echo 17"}
      - {type: shell, name: "s18", cmd: "echo 18"}
      - {type: shell, name: "s19", cmd: "echo 19"}
      - {type: shell, name: "s20", cmd: "echo 20"}
"""

RUN_ID = "20260101T000000Z-uitest"
# Second run in status needs_approval → tests the approval buttons in the modal.
RUN_ID_APPROVAL = "20260102T000000Z-uitest-appr"
RUN_RECORD_APPROVAL = {
    "id": RUN_ID_APPROVAL,
    "project": "uitest",
    "loop": "develop",
    "status": "needs_approval",
    "trigger": "manual",
    "started": "2026-01-02T00:00:00Z",
    "waiting_step": "pr",
    "approval": {"what": "Open PR", "tier": 2},
    "steps": [
        {"name": "prepare", "type": "git", "status": "pass", "summary": "ok", "duration_s": 1.0},
    ],
}
# Older needs_approval run → tests the sorting (newest first) of the
# approval list in the project view.
RUN_ID_APPROVAL_OLD = "20260101T120000Z-uitest-appr-old"
RUN_RECORD_APPROVAL_OLD = {
    "id": RUN_ID_APPROVAL_OLD,
    "project": "uitest",
    "loop": "lint",
    "status": "needs_approval",
    "trigger": "manual",
    "started": "2026-01-01T12:00:00Z",
    "waiting_step": "check",
    "approval": {"what": "Shell command: echo old", "tier": 1},
    "steps": [],
}
# 12 steps with long output each → run log overflows the modal height (scroll test).
RUN_RECORD = {
    "id": RUN_ID,
    "project": "uitest",
    "loop": "lint",
    "status": "pass",
    "trigger": "manual",
    "started": "2026-01-01T00:00:00Z",
    "finished": "2026-01-01T00:00:05Z",
    "steps": [
        {
            "name": f"step-{i:02d}",
            "type": "shell",
            "status": "pass",
            "summary": "ok",
            "duration_s": 1.2,
            "output": "\n".join(f"output line {j} of step {i}" for j in range(60)),
        }
        for i in range(12)
    ],
}
# Last run of an exhausted retry chain ("shelved" list, ADR 0036).
RUN_ID_SHELVED = "20260103T000000Z-uitest-slv"
RUN_RECORD_SHELVED = {
    "id": RUN_ID_SHELVED,
    "project": "uitest",
    "loop": "lint",
    "status": "fail",
    "trigger": "on_issue:#42",
    "trigger_key": "issue:o/r#42",
    "failure_kind": "transient",
    "error": "network timeout",
    "attempt": 3,
    "started": "2026-01-03T00:00:00Z",
    "finished": "2026-01-03T00:00:05Z",
}

# XSS regression (issue #268): names with quotes and < > must be
# rendered, clickable and code-free. XSS_PROJECT covers all three
# special characters; XSS_BREAKOUT would be a code-injection vector in an inline handler
# (onclick="selectProject('…')").
XSS_PROJECT = "a'b\"c<d"
XSS_BREAKOUT = "x');window.__pwned=1;('"


@pytest.fixture
def fabrikant_home(tmp_path, monkeypatch):
    """Isolated FABRIKANT_HOME with test spec + fake run (does not touch real data)."""
    home = tmp_path / "fabrikant_home"
    (home / "projects").mkdir(parents=True)
    (home / "runs" / "uitest").mkdir(parents=True)
    (home / "projects" / "uitest.fabrikant.yaml").write_text(SPEC_YAML.replace("__ROOT__", str(home)))
    # The develop loop's prompt_file must exist next to the spec: load refuses a missing one (ADR 0075 stage 2).
    (home / "projects" / "p.md").write_text("UI test prompt\n")
    # Raw log of the fake run → test for the log toggle in the run panel.
    (home / "runs" / "uitest" / f"{RUN_ID}.log").write_text(
        "[00:00:00] run start\n[00:00:01] step check: ok\n[00:00:05] run done\n", encoding="utf-8"
    )
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    monkeypatch.setattr(config, "STATE_DIR", home / "state")  # pause/resume tests
    for record in (RUN_RECORD, RUN_RECORD_APPROVAL, RUN_RECORD_APPROVAL_OLD):
        put_run("uitest", record)
    return home


@pytest.fixture
def fabrikant_url(fabrikant_home, live_server):
    """fabrikant HTTP server on a free port (without scheduler)."""
    return live_server()


@pytest.fixture
def page(fabrikant_url):
    """Chromium page on the UI (small viewport, so content overflows;
    browser language pinned to de-DE because the assertions expect German UI
    strings; test_i18n_browser.py covers i18n behavior)."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 560})
        pg.add_init_script("Object.defineProperty(navigator, 'language', {value: 'de-DE'});")
        pg.goto(fabrikant_url)
        pg.wait_for_selector("#projects .project")
        yield pg
        browser.close()


def _select_project(page, name="uitest"):
    page.click(f"#projects .project:has-text('{name}')")
    page.wait_for_selector("#detail .loop")


def _open_run(page, run_id):
    """Open the run modal via the runs list (history) at the end of the detail view."""
    page.click(f"#h-list .histrow[data-run='{run_id}'] .histmain")


def _open_chat(page):
    page.click("#chattoggle")
    page.wait_for_selector("#chatpanel:not(.hidden)")


def _zindex(page, sel):
    return int(page.eval_on_selector(sel, "el => getComputedStyle(el).zIndex"))


def test_project_overview_panel_and_run_location_summary(page):
    """Issue #642: the setup tab of the project page shows the overview and the run view links to it."""
    _select_project(page)
    page.click("button[data-mode='setup']")
    page.wait_for_selector("#project-overview .ovcard")
    panel = page.locator("#project-overview").inner_text()
    assert "uitest.fabrikant.yaml" in panel
    assert "main" in panel
    assert "uitest" in panel
    # All three sections show for a local-only spec (no github repository).
    assert "Identität" in panel
    assert "Ausführung" in panel
    assert "Rollen und Modelle" in panel
    assert "develop/changes" in panel and "opencode" in panel
    # One thing at a time: the setup tab hides the runs and loops, and the list tab the setup.
    assert page.is_hidden("#histview") and page.locator("#detail .loop").count() == 0
    page.click("button[data-mode='list']")
    assert page.locator("#project-overview").count() == 0
    _open_run(page, RUN_ID)
    page.wait_for_selector("#runlog .projectsummary a[data-act='open-project']")
    summary = page.locator("#runlog .projectsummary").inner_text()
    assert "uitest" in summary and "@main" in summary and "uitest.fabrikant.yaml" in summary
    page.click("#runlog .projectsummary a[data-act='open-project']")
    page.wait_for_selector("#detail:not(.hidden) .detailhead")
    # The graph has the page to itself; the chosen tab survives a new render.
    page.click("button[data-mode='graph']")
    page.wait_for_selector("#graphcanvas")
    assert page.is_hidden("#histview")
    page.click("button[data-mode='models']")
    page.evaluate("renderDetail(state.selected)")
    page.wait_for_selector("#modelstats .conntable")
    assert page.get_attribute("button[data-mode='models']", "aria-pressed") == "true"


def test_click_on_the_selected_project_deselects_it(page):
    """The second click closes the project page, also after a refresh; the next one opens it on the first tab."""
    _select_project(page)
    page.click("button[data-mode='graph']")
    page.wait_for_selector("#graphcanvas")
    page.click("#projects .project .pname")
    page.wait_for_selector("#detail #startpage")
    page.evaluate("refresh()")
    page.wait_for_timeout(300)
    assert page.locator("#projects .project.active").count() == 0
    assert page.locator("#detail-main").count() == 0
    _select_project(page)
    assert page.get_attribute("button[data-mode='list']", "aria-pressed") == "true"


def test_start_page_links_decisions_and_runs(page):
    """Without a project the page shows what matters across projects; a run row opens the run on its project page."""
    page.wait_for_selector("#startpage .needrow")
    assert page.inner_text("#startpage h1") == "2 Entscheidungen warten auf dich"
    assert page.locator("#startpage .needrow").count() == 2
    page.evaluate(
        "(id) => { startView.data.finished = [{ id, project: 'uitest', loop: 'lint', status: 'pass' }]; renderStart(); }",
        RUN_ID,
    )
    page.click("#startpage .startrow .histtitle:has-text('lint')")
    page.wait_for_selector("#runpanel:not(.hidden) .runstep")
    assert page.evaluate("location.hash") == f"#/project/uitest?run={RUN_ID}"
    page.go_back()
    page.wait_for_selector("#startpage")
    assert page.is_hidden("#runpanel")


def test_project_tab_and_run_survive_a_reload(page):
    """The URL names the project, its tab and the open run."""
    _select_project(page)
    assert page.evaluate("location.hash") == "#/project/uitest"
    for tab, content in (("setup", "#project-overview .ovcard"), ("graph", "#graphcanvas canvas")):
        page.click(f"button[data-mode='{tab}']")
        assert page.evaluate("location.hash") == f"#/project/uitest?tab={tab}"
        page.reload()
        page.wait_for_selector(content)
    page.click("button[data-mode='list']")
    _open_run(page, RUN_ID)
    page.wait_for_selector("#runlog .runstep")
    page.reload()
    page.wait_for_selector("#runlog .runstep")
    page.wait_for_selector("#detail .loop")
    page.click("#runclose")
    assert page.evaluate("location.hash") == "#/project/uitest"


def test_unknown_project_in_the_url_says_so(page, fabrikant_url):
    page.goto(f"{fabrikant_url}/#/project/nope")
    page.wait_for_function("document.querySelector('#detail').textContent.includes('nicht gefunden')")


def test_unknown_run_in_the_url_says_so(page, fabrikant_url):
    """A deleted run or a mistyped link: the server answered, so the header does not turn offline."""
    page.goto(f"{fabrikant_url}/#/project/uitest?tab=setup&run=nope")
    page.wait_for_selector("#runpanel:not(.hidden) #runlog .runerr:has-text('Run nicht gefunden')")
    assert page.evaluate("state.online") is True
    page.click("#runclose")
    assert page.evaluate("location.hash") == "#/project/uitest?tab=setup"


def test_back_while_a_run_loads_does_not_open_it(page):
    page.wait_for_selector("#startpage")
    held = []
    page.route(f"**/api/run/{RUN_ID}?*", lambda route: held.append(route))
    page.evaluate("(id) => { location.hash = projectHash({ project: 'uitest', run: id }); }", RUN_ID)
    page.wait_for_function("state.pendingRun !== null")
    page.wait_for_timeout(200)  # the request reaches the route handler
    page.go_back()
    page.wait_for_selector("#startpage")
    for route in held:
        route.continue_()
    page.wait_for_timeout(500)
    assert held and page.is_hidden("#runpanel")


def test_back_right_after_a_start_closes_the_panel(page):
    """The panel is open before the first record of the new run is there."""
    page.wait_for_selector("#startpage")
    _select_project(page)
    page.route("**/api/runs", lambda route: route.fulfill(status=202, json={"run_id": "new-run"}))
    page.route("**/api/run/new-run?*", lambda route: route.fulfill(status=404, json={"error": "not yet"}))
    page.once("dialog", lambda dlg: dlg.accept(""))  # no initial variables
    page.evaluate("startRun('uitest', 'lint')")
    page.wait_for_selector("#runpanel:not(.hidden)")
    page.go_back()
    page.wait_for_selector("#startpage")
    assert page.is_hidden("#runpanel")


def test_a_failed_run_request_is_repeated_with_the_route(page):
    """E.g. the session expired: after the login the same route loads the run."""
    page.wait_for_selector("#startpage")
    url = f"**/api/run/{RUN_ID}?*"
    page.route(url, lambda route: route.fulfill(status=500, json={"error": "boom"}))
    page.evaluate("(id) => { location.hash = projectHash({ project: 'uitest', run: id }); }", RUN_ID)
    page.wait_for_selector("#runlog .runerr:has-text('boom')")
    page.unroute(url)
    page.evaluate("applyRoute()")
    page.wait_for_selector("#runpanel:not(.hidden) .runstep")


def test_back_to_the_inbox_closes_the_run(page):
    page.evaluate("location.hash = INBOX_ROUTE")
    page.wait_for_selector("#inbox:not(.hidden)")
    page.evaluate("(id) => { location.hash = projectHash({ project: 'uitest', run: id }); }", RUN_ID)
    page.wait_for_selector("#runpanel:not(.hidden) .runstep")
    page.go_back()
    page.wait_for_selector("#inbox:not(.hidden)")
    assert page.is_hidden("#runpanel")


def test_the_start_page_says_when_decisions_cannot_be_loaded(page):
    page.wait_for_selector("#startpage")
    page.route("**/api/approvals", lambda route: route.fulfill(status=503, json={"error": "db down"}))
    page.evaluate("refresh()")
    page.wait_for_selector("#startpage .runerr:has-text('db down')")


def test_a_click_elsewhere_on_the_selected_card_keeps_the_page(page):
    """Only the project's name closes its page, not the loop list in the same card."""
    _select_project(page)
    page.click("button[data-mode='setup']")
    page.click("#projects .project.active .ploopname")
    assert page.get_attribute("button[data-mode='setup']", "aria-pressed") == "true"


def test_the_models_table_keeps_its_scroll_position(page):
    """Neither the auto-refresh nor a re-sort scrolls the wide table back to its first column."""
    page.set_viewport_size({"width": 700, "height": 800})
    _select_project(page)
    page.click("button[data-mode='models']")
    page.wait_for_selector("#modelstats .conntable")
    box = "document.querySelector('#modelstats .tablewrap')"
    left = page.evaluate(f"({box}.scrollLeft = 60, {box}.scrollLeft)")
    assert left > 0, "the table must be wider than its box"
    page.evaluate("renderDetail(state.selected)")
    assert page.evaluate(f"{box}.scrollLeft") == left
    page.evaluate("renderModelStats()")
    assert page.evaluate(f"{box}.scrollLeft") == left
    # A focused sort button that is scrolled out of view keeps the focus without pulling the table back.
    page.evaluate("document.querySelector('#modelstats [data-ms-sort]').focus({ preventScroll: true })")
    end = page.evaluate(f"({box}.scrollLeft = 10000, {box}.scrollLeft)")
    for render in ("renderDetail(state.selected)", "renderModelStats()"):
        page.evaluate(render)
        assert page.evaluate(f"{box}.scrollLeft") == end
        assert page.evaluate("document.activeElement.dataset.msSort")


def test_action_menu_stays_open_on_refresh_and_does_not_expand_the_loop(page):
    """The "⋯" menu of a loop row: the auto-refresh keeps it, a click elsewhere or Escape closes it."""
    _select_project(page)
    menu = "#loop-lint details.menu"
    page.click(f"{menu} summary")
    page.evaluate("refresh()")
    page.wait_for_timeout(300)
    assert page.locator(f"{menu}[open]").count() == 1
    assert "open" not in page.get_attribute("#loop-lint", "class").split()
    page.keyboard.press("Escape")
    assert page.locator(f"{menu}[open]").count() == 0
    page.click(f"{menu} summary")
    page.click(".detailhead h1")
    assert page.locator(f"{menu}[open]").count() == 0


def test_run_row_leads_with_the_work_item_and_names_the_failed_step(page, fabrikant_home):
    """A run row says what it was about and where it failed; the id is only in the tooltip."""
    rid = "20260105T000000Z-uitest-item"
    step = {"name": "check", "type": "shell", "status": "fail", "summary": "exit 1"}
    run_vars = {"issue_number": "7", "issue_title": "Fix <b>rounding</b>"}
    put_run("uitest", {**RUN_RECORD, "id": rid, "status": "fail", "started": "2026-01-05T00:00:00Z",
                       "finished": "2026-01-05T00:01:05Z", "vars": run_vars, "steps": [step]})  # fmt: skip
    _open_history(page)
    row = page.locator(f"#h-list .histrow[data-run='{rid}']")
    assert row.locator(".histtitle").inner_text() == "Issue #7 · Fix <b>rounding</b>"
    assert "gescheitert bei check" in row.inner_text() and "1m 5s" in row.inner_text()
    assert rid not in row.inner_text() and rid in row.locator(".histmain").get_attribute("title")


def test_project_overview_reloads_after_a_spec_change_and_shows_a_failure(page):
    """The card is not frozen at the first answer, and an error does not read "loading" for ever."""
    _select_project(page)
    page.click("button[data-mode='setup']")
    page.wait_for_selector("#project-overview .ovcard")
    page.route("**/api/projects/uitest", lambda route: route.fulfill(status=500, json={"error": "boom"}))
    page.evaluate("invalidateProjectOverview('uitest'); ensureProjectOverview('uitest')")
    page.wait_for_function("overviewError.uitest !== undefined")
    assert page.locator("#project-overview .overviewgrid").count() == 1  # the last good answer stays
    page.evaluate("delete overviewCache.uitest; refreshOverviewDisplays('uitest')")
    assert "boom" in page.locator("#project-overview").inner_text()


def test_project_view_shows_approval_count_badge(page):
    """The project view shows the number of open approval requests as a badge."""
    badge = page.locator("#projects .project .apprbadge")
    assert badge.count() == 1
    assert "2" in badge.inner_text()


def test_approval_badge_opens_inbox_filtered_by_project(page):
    """A click on the badge opens the approvals inbox, filtered to the project — without
    selecting the project (the innermost data-act wins)."""
    assert page.evaluate("state.selected") is None
    page.click("#projects .apprbadge")
    page.wait_for_selector("#inbox:not(.hidden) .inboxrow")
    assert page.evaluate("state.selected") is None, "badge click must not select the project"
    assert page.evaluate("location.hash") == "#/requests?project=uitest"
    assert page.is_hidden("#projects") and page.is_hidden("#detail")
    assert page.eval_on_selector("#inbox-project", "el => el.value") == "uitest"
    rows = page.locator("#inbox .inboxrow")
    assert rows.count() == 2
    # Oldest first (default sorting): the 2026-01-01 run before the 2026-01-02 run.
    assert rows.nth(0).get_attribute("data-id") == f"run:{RUN_ID_APPROVAL_OLD}"
    assert rows.nth(1).get_attribute("data-id") == f"run:{RUN_ID_APPROVAL}"
    # Back to the project view via the header bar.
    page.click("#navprojects")
    page.wait_for_selector("#projects:not(.hidden) .project")
    assert page.is_hidden("#inbox")


def test_inbox_item_opens_detail_with_reason_and_run_modal(page):
    """Clicking an entry opens the detail page with the approval context (what/why)
    and the approval buttons; "open run log" opens the run modal as before."""
    page.click("#inboxlink")
    page.click(f"#inbox .inboxrow[data-id='run:{RUN_ID_APPROVAL}']")
    page.wait_for_selector("#inbox .inboxdetail .runapproval")
    assert page.evaluate("location.hash") == f"#/requests/run:{RUN_ID_APPROVAL}?project=uitest"
    assert "Open PR" in page.inner_text("#inbox .runapproval")
    assert page.locator("#inbox [data-act=inbox-approve]").count() == 1
    assert page.locator("#inbox [data-act=inbox-reject]").count() == 1
    page.click("#inbox [data-act=inbox-run]")
    page.wait_for_selector("#runpanel:not(.hidden)")
    page.wait_for_function("document.querySelector('#runstatus').dataset.status === 'needs_approval'")
    # The run modal decides nothing itself: it links to where the gate is decided (ADR 0078 stage 2),
    # and offers only cancelling the waiting run (ADR 0098).
    assert page.locator("#runactions button:not([data-act=run-cancel])").count() == 0
    assert page.locator("#runactions button[data-act=run-cancel]").count() == 1
    assert page.locator("#runactions a[data-act=run-to-inbox]").count() == 1


def test_inbox_list_survives_refresh(page):
    """The inbox list survives auto-refreshes; the filter bar stays put."""
    page.click("#inboxlink")
    page.wait_for_selector("#inbox .inboxrow")
    page.select_option("#inbox-sort", "newest")
    for _ in range(3):
        page.evaluate("refresh()")
        page.wait_for_timeout(100)
    assert page.locator("#inbox .inboxrow").count() == 2
    assert page.eval_on_selector("#inbox-sort", "el => el.value") == "newest"
    assert page.locator("#inbox .inboxrow").nth(0).get_attribute("data-id") == f"run:{RUN_ID_APPROVAL}"


def test_inbox_row_tolerates_non_string_requested_at(page):
    """An entry with a non-string `requested_at` does not break the inbox list."""
    html = page.evaluate(
        """() => inboxRowHtml({kind: "run_gate", id: "run:r1", project: "p", loop: "develop", requested_at: 42,
                               step: "", reason: "", summary: "x", requested_by: ""})"""
    )
    assert 'class="inboxrow"' in html


def test_shelved_list_shows_exhausted_chain_with_actions(page, fabrikant_home):
    """ADR 0036: exhausted chain as a "shelved" badge in the project list; badge click
    shows class, last error, attempt count and the *retry now* /
    *discard* actions (like approvals)."""
    (fabrikant_home / "state").mkdir(exist_ok=True)
    put_run("uitest", RUN_RECORD_SHELVED)
    (fabrikant_home / "state" / "retry-chains.json").write_text(
        json.dumps(
            {
                "uitest::lint::issue:o/r#42": {
                    "project": "uitest",
                    "loop": "lint",
                    "trigger_key": "issue:o/r#42",
                    "state": "exhausted",
                    "next_attempt_at": "",
                    "last_run_id": RUN_ID_SHELVED,
                    "claimed_run_id": "",
                    "created": "2026-01-01T00:00:00Z",
                    "updated": "2026-01-03T00:00:00Z",
                }
            }
        )
    )
    page.reload()
    page.wait_for_selector("#projects .shelvedbadge")
    badge = page.locator("#projects .shelvedbadge")
    assert badge.count() == 1
    assert "1" in badge.inner_text()
    page.click("#projects .shelvedbadge")  # selecting the project need not happen (stopPropagation)
    page.wait_for_selector("#projects .shelvedline")
    line = page.locator("#projects .shelvedline")
    assert line.count() == 1
    text = line.inner_text()
    assert "lint" in text
    assert "vorübergehend" in text
    assert "issue:o/r#42" in text
    assert "Versuch 3" in text
    assert "network timeout" in text
    assert line.locator("button.run", has_text="jetzt erneut").count() == 1
    assert line.locator("button.ghost", has_text="verwerfen").count() == 1


def test_detail_view_is_scrollable(page):
    """The project detail view must scroll when content overflows."""
    _select_project(page)
    box = page.eval_on_selector(
        "#detail", "el => ({sh: el.scrollHeight, ch: el.clientHeight, oy: getComputedStyle(el).overflowY})"
    )
    assert box["oy"] == "auto"
    assert box["sh"] > box["ch"], f"detail view should overflow (sh={box['sh']}, ch={box['ch']})"
    # Scrolling works: scrollTop can be set and sticks.
    page.eval_on_selector("#detail", "el => { el.scrollTop = 120; }")
    assert page.eval_on_selector("#detail", "el => el.scrollTop") >= 100


def test_chat_does_not_block_detail_content(page):
    """With the chat open, detail content can be scrolled beyond it."""
    _select_project(page)
    _open_chat(page)
    assert "chat-open" in page.get_attribute("body", "class")
    # Padding-bottom compensates the chat height → content scrolls over the panel.
    pad = page.eval_on_selector("#detail", "el => parseInt(getComputedStyle(el).paddingBottom)")
    assert pad >= 340, f"padding-bottom should compensate the chat height (is {pad})"
    # Scroll the last loop to the top → it lies above the chat panel.
    page.eval_on_selector("#detail", "el => { el.scrollTop = el.scrollHeight; }")
    big = page.locator("#loop-big")
    assert big.is_visible()
    r = big.bounding_box()
    chat_top = page.eval_on_selector("#chatpanel", "el => el.getBoundingClientRect().top")
    assert r["y"] + r["height"] <= chat_top + 1, "last loop must lie above the chat panel"


def _say(page, text):
    """Send a chat message without waiting for its answer."""
    page.fill("#chatinput", text)
    page.press("#chatinput", "Enter")


def test_chat_continues_its_stored_session(page, monkeypatch):
    """Messages of one page go to one session per project, also after a cancelled one; a session that is gone is
    replaced by a new one (#740)."""
    from fabrikant import chat, chat_sessions

    release = threading.Event()

    def answer(message, cancel_event=None, req_id="", tool_user=None, run=None):
        if message == "langsam":
            release.wait(10)
        return f"Antwort auf {message}"

    def stored():
        store = chat_sessions.store()
        sessions = store.list(chat_sessions.LOCAL_OWNER).items
        return [(s.id, [t.message for t in store.get(s.owner, s.id)[1]]) for s in sessions]

    monkeypatch.setattr(chat, "_llm_chat", answer)
    _open_chat(page)
    _say(page, "langsam")
    page.wait_for_selector("#chatlog .cancel")
    page.fill("#chatinput", "zu früh")
    page.press("#chatinput", "Enter")
    assert page.input_value("#chatinput") == "zu früh"  # one message at a time: it waits in the input
    with page.expect_response("**/api/chat/cancel"):
        page.click("#chatlog .cancel")
    release.set()
    page.wait_for_function("chatAbort === null")
    _say(page, "eins")
    page.wait_for_selector("#chatlog :text('Antwort auf eins')")
    [(first, messages)] = stored()
    assert messages == ["langsam", "eins"]

    chat_sessions.store().delete(chat_sessions.LOCAL_OWNER, first)
    _say(page, "zwei")
    page.wait_for_selector("#chatlog :text('404')")
    _say(page, "drei")
    page.wait_for_selector("#chatlog :text('Antwort auf drei')")
    assert [messages for _, messages in stored()] == [["drei"]]


def _chat_metrics(page):
    """Rendered chat height and the detail column's bottom padding."""
    return page.eval_on_selector(
        "#chatpanel",
        "el => ({height: el.getBoundingClientRect().height, "
        "top: el.getBoundingClientRect().top, "
        "pad: Number.parseInt(getComputedStyle(document.querySelector('#detail')).paddingBottom, 10)})",
    )


def _drag_chat_edge(page, delta_y):
    """Drag the chat panel's top edge by delta_y pixels (negative drags up = taller)."""
    box = page.locator("#chatresize").bounding_box()
    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x, y + delta_y, steps=5)
    page.mouse.up()


def test_chat_panel_is_resizable_clamped_and_persisted(page):
    """Dragging the top edge resizes the panel, clamps it, shares padding, and survives reload."""
    _select_project(page)
    _open_chat(page)
    m = _chat_metrics(page)
    assert m["height"] == 340
    assert m["pad"] == 340 + 16

    # Drag up by 60 px → taller; scroll compensation follows the same height.
    _drag_chat_edge(page, -60)
    m = _chat_metrics(page)
    assert 399 <= m["height"] <= 401, m
    assert m["pad"] == round(m["height"]) + 16
    # Content scrolled to the end stays above the panel's top edge.
    page.eval_on_selector("#detail", "el => { el.scrollTop = el.scrollHeight; }")
    big = page.locator("#loop-big")
    r = big.bounding_box()
    assert r["y"] + r["height"] <= m["top"] + 1

    # Dragging past the bounds clamps at 80% of the viewport (560 * 0.8 = 448) and at 180 px.
    _drag_chat_edge(page, -160)  # to the top of the viewport: would be 560 → clamp 448
    assert _chat_metrics(page)["height"] == 448
    _drag_chat_edge(page, 440)  # to the bottom: would be 8 → clamp 180
    m = _chat_metrics(page)
    assert m["height"] == 180
    assert m["pad"] == 180 + 16

    # Chosen height survives a reload and is restored on open with its compensation.
    _drag_chat_edge(page, -220)  # 180 → 400
    assert page.evaluate("localStorage.getItem('fabrikant.chatHeight')") == "400"
    page.reload()
    page.wait_for_selector("#detail .loop")  # the URL keeps the project open
    _open_chat(page)
    m = _chat_metrics(page)
    assert m["height"] == 400
    assert m["pad"] == 400 + 16
    page.eval_on_selector("#detail", "el => { el.scrollTop = el.scrollHeight; }")
    r = page.locator("#loop-big").bounding_box()
    assert r["y"] + r["height"] <= m["top"] + 1

    # No stored preference → previous default height.
    page.evaluate("localStorage.clear()")
    page.reload()
    page.wait_for_selector("#projects .project")
    _open_chat(page)
    assert _chat_metrics(page)["height"] == 340

    # Stored out-of-bounds values clamp; unreadable values fall back to the default.
    for stored, expected in (("9999", 448), ("10", 180), ("nonsense", 340)):
        page.evaluate("v => localStorage.setItem('fabrikant.chatHeight', v)", stored)
        page.reload()
        page.wait_for_selector("#projects .project")
        _open_chat(page)
        assert _chat_metrics(page)["height"] == expected, stored


def test_run_panel_is_modal_above_chat(page):
    """Run panel is a modal with a higher z-index than the chat panel."""
    _select_project(page)
    _open_chat(page)
    _open_run(page, RUN_ID)
    page.wait_for_selector("#runpanel:not(.hidden)")
    assert _zindex(page, "#runpanel") > _zindex(page, "#chatpanel")
    # Backdrop is visible and lies above the chat.
    assert page.locator("#runbackdrop").is_visible()
    assert _zindex(page, "#runbackdrop") > _zindex(page, "#chatpanel")
    # Element at the center of the run panel belongs to the run panel (not the chat).
    mid = page.eval_on_selector(
        "#runpanel",
        "el => { const r = el.getBoundingClientRect(); "
        "const t = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2); "
        "return t ? (t.closest('#runpanel') !== null) : false; }",
    )
    assert mid, "center of the run panel must be occupied by the run panel (not the chat)"


def test_run_log_is_scrollable(page):
    """The run log scrolls when output is long."""
    _select_project(page)
    _open_run(page, RUN_ID)
    page.wait_for_selector("#runpanel:not(.hidden)")
    box = page.eval_on_selector(
        "#runlog", "el => ({sh: el.scrollHeight, ch: el.clientHeight, oy: getComputedStyle(el).overflowY})"
    )
    assert box["oy"] == "auto"
    assert box["sh"] > box["ch"], "run log should overflow"
    page.eval_on_selector("#runlog", "el => { el.scrollTop = 200; }")
    assert page.eval_on_selector("#runlog", "el => el.scrollTop") >= 150


def test_run_modal_tabs_log_and_transcript(page):
    """Tabs overview/log/transcript: log comes via SSE, overview is the default."""
    _select_project(page)
    _open_run(page, RUN_ID)
    page.wait_for_selector("#runpanel:not(.hidden)")
    assert page.locator("#runlog .runrawlog").count() == 0
    page.click('#runtabs [data-tab="log"]')
    page.wait_for_function("document.querySelector('#runlog .runrawlog')?.textContent.includes('run done')")
    assert "run start" in page.eval_on_selector("#runlog .runrawlog", "el => el.textContent")
    assert page.is_visible("#runfollow")
    page.click('#runtabs [data-tab="transcript"]')
    page.wait_for_selector("#runlog .runtranscript")
    assert not page.is_visible("#runfollow")
    page.click('#runtabs [data-tab="overview"]')
    page.wait_for_function("document.querySelector('#runlog .runrawlog') === null")


def test_run_overview_shows_planned_chain_from_snapshot(page, fabrikant_home):
    """#259: the overview shows the full planned chain from the run's spec snapshot, not the current spec;
    pending, repeated (collapsed with round), pulsing running, pass/fail and skipped states are visible."""
    from fabrikant.runstore import STORE
    from fabrikant.specs.snapshot import build_snapshot

    run_id = "20260104T000000Z-uitest-chain"
    spec = {
        "name": "uitest",
        "loops": {
            "lint": {
                "steps": [
                    {"name": "prepare", "type": "git"},
                    {"name": "review", "type": "pr_review", "max_rounds": 3},
                    {"name": "gate", "type": "shell", "fix_round": {"max": 2}},
                    {"name": "deploy", "type": "shell"},
                    {"name": "skipped step", "type": "shell"},
                    {"name": "active", "type": "agent"},
                    {"name": "later", "type": "shell"},
                ]
            }
        },
    }
    put_run(
        "uitest",
        {
            "id": run_id,
            "project": "uitest",
            "loop": "lint",
            "status": "running",
            "trigger": "manual",
            "started": "2026-01-04T00:00:00Z",
            "steps": [
                {"name": "prepare", "type": "git", "status": "pass", "summary": "ok"},
                {
                    "name": "review",
                    "type": "pr_review",
                    "status": "pass",
                    "summary": "ok",
                    "extra_records": [
                        {"name": "review · fix 1", "type": "agent", "status": "pass"},
                        {"name": "review · check 1", "type": "shell", "status": "pass"},
                        {"name": "review · round 2", "type": "agent", "status": "pass"},
                        {"name": "review · fix 2", "type": "agent", "status": "pass"},
                        {"name": "review · check 4", "type": "shell", "status": "pass"},
                        {"name": "review · round 3", "type": "agent", "status": "pass"},
                    ],
                },
                {
                    "name": "gate",
                    "type": "shell",
                    "status": "fail",
                    "summary": "red",
                    "extra_records": [
                        {"name": "gate · fix 1", "type": "agent", "status": "pass"},
                        {"name": "gate · retry 1", "type": "shell", "status": "pass", "summary": "green"},
                    ],
                },
                {"name": "deploy", "type": "shell", "status": "fail", "summary": "boom"},
                {"name": "skipped step", "type": "shell", "status": "skipped", "summary": "not needed"},
                {"name": "active", "type": "agent", "status": "running"},
            ],
        },
    )
    assert STORE.put_spec_snapshot(run_id, build_snapshot(spec))
    _select_project(page)
    _open_run(page, run_id)
    page.wait_for_selector("#runpanel:not(.hidden)")
    page.click('#runtabs [data-tab="overview"]')
    page.wait_for_selector("#runlog .runchain .chainstep")
    steps = page.evaluate(
        """() => [...document.querySelectorAll('#runlog .runchain .chainstep')].map((el) => ({
            name: el.querySelector('.rsname').textContent,
            cls: el.className,
            icon: el.querySelector('.rsicon').textContent,
            round: el.querySelector('.chainround')?.textContent || '',
            trace: el.dataset.traceStep || '',
        }))"""
    )
    # Snapshot order (the current project spec's lint loop has only a "check" step).
    assert [s["name"] for s in steps] == [
        "prepare",
        "review",
        "gate",
        "deploy",
        "skipped step",
        "active",
        "later",
    ]
    by_name = {s["name"]: s for s in steps}
    assert "pass" in by_name["prepare"]["cls"].split()
    assert {"pass", "repeat"} <= set(by_name["review"]["cls"].split())
    assert by_name["review"]["round"] == "Runde 3"
    assert {"pass", "repeat"} <= set(by_name["gate"]["cls"].split())  # passing retry decides the gate
    assert by_name["gate"]["round"] == "Runde 1"
    assert "fail" in by_name["deploy"]["cls"].split()
    assert "skipped" in by_name["skipped step"]["cls"].split() and by_name["skipped step"]["icon"] == "–"
    assert "running" in by_name["active"]["cls"].split()
    assert "pending" in by_name["later"]["cls"].split() and by_name["later"]["icon"] == "○"
    assert by_name["later"]["trace"] == ""
    assert page.eval_on_selector("#runlog .chainstep.running", "el => getComputedStyle(el).animationName") != "none"


def test_run_overview_live_repeated_step_shows_current_round_running(page, fabrikant_home):
    """A running repeated step is one chain element marked running with its live round (not a check)."""
    from fabrikant.runstore import STORE
    from fabrikant.specs.snapshot import build_snapshot

    run_id = "20260105T000000Z-uitest-live-round"
    spec = {
        "name": "uitest",
        "loops": {
            "lint": {
                "steps": [
                    {"name": "review", "type": "pr_review", "max_rounds": 3},
                    {"name": "later", "type": "shell"},
                ]
            }
        },
    }
    put_run(
        "uitest",
        {
            "id": run_id,
            "project": "uitest",
            "loop": "lint",
            "status": "running",
            "trigger": "manual",
            "started": "2026-01-05T00:00:00Z",
            "steps": [
                {
                    "name": "review",
                    "type": "pr_review",
                    "status": "running",
                    "extra_records": [
                        {"name": "review · fix 1", "type": "agent", "status": "pass"},
                        {"name": "review · check 1", "type": "shell", "status": "pass"},
                        {"name": "review · round 2", "type": "agent", "status": "running"},
                    ],
                }
            ],
        },
    )
    assert STORE.put_spec_snapshot(run_id, build_snapshot(spec))
    _select_project(page)
    _open_run(page, run_id)
    page.wait_for_selector("#runpanel:not(.hidden)")
    page.click('#runtabs [data-tab="overview"]')
    page.wait_for_selector("#runlog .runchain .chainstep")
    steps = page.evaluate(
        """() => [...document.querySelectorAll('#runlog .runchain .chainstep')].map((el) => ({
            name: el.querySelector('.rsname').textContent,
            cls: el.className,
            icon: el.querySelector('.rsicon').textContent,
            round: el.querySelector('.chainround')?.textContent || '',
            trace: el.dataset.traceStep || '',
        }))"""
    )
    assert [s["name"] for s in steps] == ["review", "later"]
    review, later = steps
    assert {"running", "repeat"} <= set(review["cls"].split())
    assert review["icon"] == "▶"
    assert review["round"] == "Runde 2"
    assert review["trace"] == "review · round 2"
    assert "pending" in later["cls"].split() and later["icon"] == "○"
    assert page.eval_on_selector("#runlog .chainstep.running", "el => getComputedStyle(el).animationName") != "none"


def test_opened_running_run_polls_and_updates_the_overview_chain(page, fabrikant_home):
    """A running run opened from the run list keeps polling: the overview chain advances to its live state."""
    from fabrikant.runstore import STORE
    from fabrikant.specs.snapshot import build_snapshot

    run_id = "20260106T000000Z-uitest-opened-running"
    spec = {
        "name": "uitest",
        "loops": {
            "lint": {
                "steps": [
                    {"name": "gate", "type": "shell", "fix_round": {"max": 2}},
                    {"name": "later", "type": "shell"},
                ]
            }
        },
    }
    put_run(
        "uitest",
        {
            "id": run_id,
            "project": "uitest",
            "loop": "lint",
            "status": "running",
            "trigger": "manual",
            "started": "2026-01-06T00:00:00Z",
            "steps": [
                {
                    "name": "gate",
                    "type": "shell",
                    "status": "fail",
                    "summary": "red",
                    "extra_records": [
                        {"name": "gate · fix 1", "type": "agent", "status": "pass"},
                        {"name": "gate · retry 1", "type": "shell", "status": "fail", "summary": "red"},
                        {"name": "gate · fix 2", "type": "agent", "status": "running"},
                    ],
                }
            ],
        },
    )
    assert STORE.put_spec_snapshot(run_id, build_snapshot(spec))
    _select_project(page)
    _open_run(page, run_id)
    page.wait_for_selector("#runpanel:not(.hidden)")
    page.click('#runtabs [data-tab="overview"]')
    page.wait_for_selector("#runlog .runchain .chainstep.running")
    gate = page.evaluate(
        """() => {
            const el = document.querySelector('#runlog .runchain .chainstep');
            return {
                cls: el.className,
                round: el.querySelector('.chainround')?.textContent || '',
                icon: el.querySelector('.rsicon').textContent,
            };
        }"""
    )
    assert {"running", "repeat"} <= set(gate["cls"].split())
    assert gate["round"] == "Runde 2" and gate["icon"] == "▶"

    rec = stored_run(run_id, "uitest")
    rec["status"] = "pass"
    rec["steps"][0]["extra_records"] = [
        {"name": "gate · fix 1", "type": "agent", "status": "pass"},
        {"name": "gate · retry 1", "type": "shell", "status": "fail", "summary": "red"},
        {"name": "gate · fix 2", "type": "agent", "status": "pass"},
        {"name": "gate · retry 2", "type": "shell", "status": "pass", "summary": "green"},
    ]
    rec["steps"].append({"name": "later", "type": "shell", "status": "pass", "summary": "ok"})
    put_run("uitest", rec)
    page.wait_for_function(
        """() => {
            const el = document.querySelector('#runlog .runchain .chainstep');
            return el && el.classList.contains('pass') && !el.classList.contains('running');
        }""",
        timeout=6000,
    )
    steps = page.evaluate(
        """() => [...document.querySelectorAll('#runlog .runchain .chainstep')].map((el) => ({
            name: el.querySelector('.rsname').textContent,
            cls: el.className,
            round: el.querySelector('.chainround')?.textContent || '',
        }))"""
    )
    assert [(s["name"], "pass" in s["cls"].split(), s["round"]) for s in steps] == [
        ("gate", True, "Runde 2"),
        ("later", True, ""),
    ]


def _put_chain_run(run_id, steps, status="running"):
    """A stored run of a loop with the planned steps ``first``, ``second`` and ``third``."""
    from fabrikant.runstore import STORE
    from fabrikant.specs.snapshot import build_snapshot

    names = ("first", "second", "third")
    spec = {"name": "uitest", "loops": {"lint": {"steps": [{"name": n, "type": "shell"} for n in names]}}}
    record = {
        "id": run_id,
        "project": "uitest",
        "loop": "lint",
        "status": status,
        "trigger": "manual",
        "started": "2026-01-07T00:00:00Z",
        "steps": steps,
    }
    put_run("uitest", record)
    assert STORE.put_spec_snapshot(run_id, build_snapshot(spec))


def test_step_bar_of_a_live_run_shows_steps_skipped_at_its_end(page, fabrikant_home):
    """Skipped steps have no log line: the step bar takes them from the record once the run has ended."""
    run_id = "20260107T000000Z-uitest-live-skipped"
    _put_chain_run(run_id, [{"name": "first", "type": "shell", "status": "running"}])
    _select_project(page)
    _open_run(page, run_id)
    page.wait_for_selector("#runlog .logchip.pending:has-text('third')")

    rec = stored_run(run_id, "uitest")
    rec["status"] = "pass"
    rec["steps"] = [
        {"name": "first", "type": "shell", "status": "pass"},
        {"name": "second", "type": "shell", "status": "skipped"},
        {"name": "third", "type": "shell", "status": "skipped"},
    ]
    put_run("uitest", rec)
    page.wait_for_selector("#runlog .logchip.skipped:has-text('third')", timeout=6000)
    assert page.locator("#runlog .logchip.skipped").count() == 2
    assert page.locator("#runlog .logchip.pending").count() == 0


def test_polling_keeps_the_scroll_position_of_the_overview(page, fabrikant_home):
    run_id = "20260108T000000Z-uitest-scroll"
    output = "line\n" * 400
    _put_chain_run(run_id, [{"name": "first", "type": "shell", "status": "running", "output": output}])
    _select_project(page)
    _open_run(page, run_id)
    page.click('#runtabs [data-tab="overview"]')
    page.wait_for_selector("#runlog .chainstep.running")
    page.add_style_tag(content="#runlog .rsoutput { max-height: none !important; }")
    assert page.eval_on_selector("#runlog", "el => el.scrollHeight > el.clientHeight + 200")
    page.eval_on_selector("#runlog", "el => { el.scrollTop = 40; }")

    rec = stored_run(run_id, "uitest")
    rec["steps"][0]["status"] = "pass"
    rec["steps"].append({"name": "second", "type": "shell", "status": "running"})
    put_run("uitest", rec)
    page.wait_for_selector("#runlog .chainstep.running:has-text('second')", timeout=6000)
    assert page.eval_on_selector("#runlog", "el => el.scrollTop") == 40


def test_output_scroll_positions_do_not_carry_over_to_another_run(page, fabrikant_home):
    ids = ["20260108T000002Z-uitest-scroll-a", "20260108T000003Z-uitest-scroll-b"]
    for run_id in ids:
        _put_chain_run(run_id, [{"name": "first", "type": "shell", "status": "pass", "output": f"{run_id}\n" * 200}])
    _select_project(page)
    _open_run(page, ids[0])
    page.click('#runtabs [data-tab="overview"]')
    page.wait_for_selector("#runlog .rsoutput")
    page.eval_on_selector("#runlog .rsoutput", "el => { el.scrollTop = 120; }")
    page.evaluate("(rec) => setRunRecord({...rec, status: 'pass'})", stored_run(ids[1], "uitest"))
    assert ids[1] in page.locator("#runlog .rsoutput").inner_text()
    assert page.eval_on_selector("#runlog .rsoutput", "el => el.scrollTop") == 0


def test_polling_keeps_the_scroll_position_inside_a_step_output(page, fabrikant_home):
    run_id = "20260108T000001Z-uitest-inner-scroll"
    first = {"name": "first", "type": "shell", "status": "running", "output": "line\n" * 200}
    _put_chain_run(run_id, [first])
    _select_project(page)
    _open_run(page, run_id)
    page.click('#runtabs [data-tab="overview"]')
    page.wait_for_selector("#runlog .rsoutput")
    page.eval_on_selector("#runlog .rsoutput", "el => { el.scrollTop = 50; window.outputBox = el; }")
    # An unchanged record leaves the elements alone, so a text selection survives as well.
    page.evaluate("() => setRunRecord({...runPanelRec})")
    assert page.evaluate("() => window.outputBox.isConnected && window.outputBox.scrollTop") == 50

    rec = stored_run(run_id, "uitest")
    rec["steps"][0]["status"] = "pass"
    rec["steps"].append({"name": "second", "type": "shell", "status": "running"})
    put_run("uitest", rec)
    page.wait_for_selector("#runlog .chainstep.running:has-text('second')", timeout=6000)
    assert page.eval_on_selector("#runlog .rsoutput", "el => el.scrollTop") == 50


def test_polling_does_not_scroll_the_log_without_new_text(page, fabrikant_home):
    """Following scrolls for new log text only: a poll that refreshes the step bar leaves the reader in place."""
    page.evaluate(
        """() => {
            openRunPanel('uitest / lint', 'running');
            runTab = 'log';
            runPanelRec = {id: 'r-log', project: 'uitest', loop: 'lint', status: 'running', steps: [],
                chain: [{name: 'first', type: 'shell', repeat: false}, {name: 'second', type: 'shell', repeat: false}]};
            runLogView = new RunLogView(document.querySelector('#runlog'));
            runLogView.append('[00:00:01] ▶ first [shell]\\n' + '[00:00:02]   line\\n'.repeat(300));
        }"""
    )
    assert page.is_checked("#runfollow")
    assert page.eval_on_selector("#runlog", "el => el.scrollTop") > 100
    page.eval_on_selector("#runlog", "el => { el.scrollTop = 100; }")
    page.evaluate(
        """() => setRunRecord({...runPanelRec, steps: [
            {name: 'first', type: 'shell', status: 'running'}, {name: 'second', type: 'shell', status: 'skipped'}]})"""
    )
    assert page.locator("#runlog .logchip.skipped").count() == 1
    assert page.eval_on_selector("#runlog", "el => el.scrollTop") == 100
    page.evaluate("() => runLogView.append('[00:00:03]   more\\n')")
    assert page.eval_on_selector("#runlog", "el => el.scrollTop") > 100


@pytest.mark.parametrize("action", ["close", "open_other"])
def test_a_late_poll_answer_does_not_bring_back_its_run(page, fabrikant_home, action):
    """The answer of a poll that was on its way when the panel was closed or another run opened is dropped."""
    polled, other = "20260109T000000Z-uitest-polled", "20260109T000001Z-uitest-other"
    _put_chain_run(polled, [{"name": "first", "type": "shell", "status": "running"}])
    _put_chain_run(other, [{"name": "first", "type": "shell", "status": "pass"}], status="pass")
    _select_project(page)
    _open_run(page, polled)
    page.wait_for_selector("#runpanel:not(.hidden)")
    page.evaluate(
        """(id) => {
            const real = window.api;
            const gate = new Promise((resolve) => { window.releasePoll = resolve; });
            window.api = async (path, ...rest) => {
                if (path.includes(id)) await gate;
                return real(path, ...rest);
            };
            window.latePoll = pollRunById('uitest', id);
        }""",
        polled,
    )
    if action == "close":
        page.evaluate("() => closeRun()")
    else:
        page.evaluate("(id) => openRun(id, 'uitest')", other)
        page.wait_for_function("(id) => runPanelRec && runPanelRec.id === id", arg=other)
    page.evaluate("async () => { window.releasePoll(); await window.latePoll; }")
    if action == "close":
        assert "hidden" in page.get_attribute("#runpanel", "class").split()
    else:
        assert page.evaluate("() => runPanelRec.id") == other
        assert other in page.inner_text("#runtitle")


def test_run_modal_trace_tab(page, fabrikant_home):
    """#128: trace tab shows the chronological step timeline from the session log:
    step header (status, duration, usage), agent events as drill-down, artifact list."""
    from fabrikant import sessionlog

    lg = sessionlog.SessionLog(RUN_ID, "uitest", "lint")
    lg.start()
    lg.event("step_start", step_name="step-00", step_type="shell")
    lg.event("prompt", step_name="step-00", step_type="agent", text="do the thing")
    lg.event(
        "tool_call",
        step_name="step-00",
        step_type="agent",
        tool={"name": "bash", "cmd": "make", "ts": "2001-01-01T00:00:00+00:00"},
    )
    lg.event("message", step_name="step-00", step_type="agent", text="all good")
    lg.event(
        "step_done",
        step_name="step-00",
        step_type="shell",
        status="pass",
        duration_s=5.0,
        usage={"model": "m", "total_tokens": 1234, "cost_usd": 0.02},
    )
    lg.artifact("step-00", "report", "/tmp/report.md")
    lg.finish("pass")

    # Verdict lives in the run record (not the session log): give step-00 one.
    rec = stored_run(RUN_ID, "uitest")
    rec["steps"][0]["verdict"] = "pass"
    put_run("uitest", rec)

    _select_project(page)
    _open_run(page, RUN_ID)
    page.wait_for_selector("#runpanel:not(.hidden)")
    page.click('#runtabs [data-tab="trace"]')
    page.wait_for_selector("#runlog .runtrace")
    page.wait_for_function("document.querySelector('#runlog .trace-step .trace-stepname')?.textContent === 'step-00'")
    assert page.locator("#runlog .trace-step").count() == 1
    head = page.eval_on_selector("#runlog .trace-step .trace-stephead", "el => el.textContent")
    assert "5s" in head and "1.2k" in head  # duration + compact token count
    assert page.locator("#runlog .trace-step .badge.verdict").count() == 1  # verdict from the run record
    # Agent events as (collapsed) drill-down
    assert page.locator("#runlog .trace-event").count() == 3
    assert page.locator("#runlog .trace-event-tool_call").count() == 1
    # Tool calls with the time of the call (not the event write time, cf. issue #252)
    tool_head = page.eval_on_selector("#runlog .trace-event-tool_call summary", "el => el.textContent")
    assert "2001-01-01T00:00:00+00:00" in tool_head
    # Artifact list
    assert page.locator("#runlog .trace-artifact").count() == 1
    assert "/tmp/report.md" in page.eval_on_selector("#runlog .trace-artifact", "el => el.textContent")


def test_trace_groups_events_by_step_and_collapses(page, fabrikant_home, monkeypatch):
    """#260: trace events sit inside their step; steps collapse, review rounds/fix sessions show
    their record name in the header, and the overview jumps to the step's trace header."""
    from fabrikant import gitops, sessionlog
    from fabrikant.engine import run_loop
    from fabrikant.steps import pr_review

    project = "prtrace"
    root = fabrikant_home / f"root-{project}"
    root.mkdir()
    (fabrikant_home / "projects" / f"{project}.fabrikant.yaml").write_text(
        "\n".join(
            [
                f"name: {project}",
                f"root: {root}",
                "loops:",
                "  review:",
                "    steps:",
                "      - name: review",
                "        type: pr_review",
                "        repo: o/r",
                "        model: review-model",
                "        max_rounds: 1",
            ]
        )
        + "\n"
    )
    old_head, new_head = "a" * 40, "b" * 40
    pr_number, pr_head_ref = 7, "feature/x"
    verdicts = [
        json.dumps(
            {"verdict": "changes_requested", "findings": [{"severity": "high", "text": "bug"}], "summary": "fix it"}
        ),
        json.dumps({"verdict": "approved", "findings": [], "summary": "ok"}),
    ]
    state = {"head": old_head, "reviews": 0}

    def _api(method, url, token, payload=None, accept=None):
        if method == "GET" and url.endswith(f"/pulls/{pr_number}/reviews"):
            return []
        if method == "GET" and url.endswith("/user"):
            return {"login": "reviewer-app" if "reviewer" in token else "builder-app"}
        if method == "GET" and url.endswith(f"/pulls/{pr_number}"):
            return {
                "number": pr_number,
                "title": "test PR",
                "state": "open",
                "merged": False,
                "mergeable": True,
                "mergeable_state": "clean",
                "html_url": f"https://github.com/o/r/pull/{pr_number}",
                "head": {"sha": state["head"], "ref": pr_head_ref, "repo": {"full_name": "o/r"}},
                "base": {"ref": "main", "repo": {"full_name": "o/r"}},
                "user": {"login": "builder-app"},
            }
        if method == "GET" and "/rules/branches/" in url:
            return []
        if method == "GET" and url.endswith("/protection"):
            return {}
        if url.endswith("/graphql"):
            return {"data": {"repository": {"pullRequest": {}}}}
        return {}

    def _agent(ctx, step, emit, backend, prompt):
        name = step.get("name", "agent")
        lg = ctx.get("log")
        if lg is not None:
            lg.event("prompt", step_name=name, step_type="agent", text=f"{name} prompt")
            lg.event("tool_call", step_name=name, step_type="agent", tool={"name": "bash", "cmd": f"echo {name}"})
            lg.event("message", step_name=name, step_type="agent", text=f"{name} answer")
        if "You are the developer" in prompt:
            return {"ok": True, "output": "fixed", "usage": {"total_tokens": 1}}
        state["reviews"] += 1
        return {"ok": True, "output": verdicts[state["reviews"] - 1], "usage": {"total_tokens": 1}}

    def _git(ctx, base, *args):
        if args == ("status", "--porcelain"):
            return "M f.txt"
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return pr_head_ref
        if args == ("rev-parse", "HEAD"):
            return new_head
        return ""

    def _push(base, branch):
        state["head"] = new_head
        return ""

    monkeypatch.setattr(gitops, "_gh_api", _api)
    monkeypatch.setattr(gitops, "_gh_token", lambda role="dev": f"tok-{role}")
    monkeypatch.setattr(gitops, "_gh_token_safe", lambda role="dev": f"tok-{role}")
    monkeypatch.setattr(gitops, "_gh_diff", lambda repo, n, tok: "diff --git a/f.txt b/f.txt\n")
    monkeypatch.setattr(pr_review, "_step_agent_backend", _agent)
    monkeypatch.setattr(pr_review, "_HEAD_SYNC_INTERVAL_S", 0)
    monkeypatch.setattr(pr_review, "_git", _git)
    monkeypatch.setattr(pr_review, "push_branch", _push)
    rec = run_loop(
        project,
        "review",
        trigger=f"on_pr:#{pr_number}",
        initial_vars={
            "pr_number": str(pr_number),
            "pr_url": f"https://github.com/o/r/pull/{pr_number}",
            "pr_head_ref": pr_head_ref,
            "pr_head_sha": old_head,
            "last_agent_backend": "opencode",
            "last_agent_model": "builder-model",
        },
    )
    assert rec["status"] == "pass"
    rid = rec["id"]
    # The real run logged each agent session under its own record name.
    events = sessionlog.session_log_dump(rid)["events"]
    assert [e["step_name"] for e in events if e["kind"] == "prompt"] == [
        "review",
        "review · fix 1",
        "review · round 2",
    ]

    page.reload()
    page.wait_for_selector("#projects .project")
    _select_project(page, project)
    _open_run(page, rid)
    page.wait_for_selector("#runpanel:not(.hidden)")
    page.wait_for_selector("#runlog .runstep .rsoutput")
    # Clicking/selecting output text does not jump to the trace.
    output = '#runlog .runstep[data-trace-step="review"] .rsoutput'
    page.click(output)
    page.wait_for_timeout(100)
    assert page.eval_on_selector('#runtabs [data-tab="overview"]', "el => el.classList.contains('active')")
    page.evaluate(
        """sel => {
            const pre = document.querySelector(sel);
            const range = document.createRange();
            range.selectNodeContents(pre);
            const selection = getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            pre.click();
        }""",
        output,
    )
    page.wait_for_timeout(100)
    assert page.eval_on_selector('#runtabs [data-tab="overview"]', "el => el.classList.contains('active')")
    # The overview row itself is an anchor into the trace header (opens the step).
    page.click('#runlog .runstep[data-trace-step="review"] .rsname')
    page.wait_for_function("document.querySelectorAll('#runlog .trace-step').length === 3")
    review = page.locator('#runlog .trace-step[data-step="review"]')
    fix1 = page.locator('#runlog .trace-step[data-step="review · fix 1"]')
    round2 = page.locator('#runlog .trace-step[data-step="review · round 2"]')
    # Each event is visibly inside the step it belongs to; no orphan agent blocks.
    for name, block in (("review", review), ("review · fix 1", fix1), ("review · round 2", round2)):
        assert block.count() == 1
        assert block.locator(".trace-event").count() == 3
        assert block.locator(".trace-event-prompt .trace-text").text_content() == f"{name} prompt"
        assert block.locator(".trace-event-message .trace-text").text_content() == f"{name} answer"
        assert f"echo {name}" in block.locator(".trace-event-tool_call .trace-tool").text_content()
    assert page.locator("#runlog .trace-step").count() == 3
    assert review.get_attribute("open") is not None
    assert fix1.get_attribute("open") is None
    assert round2.get_attribute("open") is None
    assert not fix1.locator(".trace-events").is_visible()
    # Header shows name, type, round and status.
    head = review.locator(".trace-stephead").inner_text()
    assert "review" in head and "[pr_review]" in head
    assert review.locator(".trace-status").inner_text().strip()
    assert round2.locator(".trace-stepname").inner_text() == "review"
    assert "2" in round2.locator(".trace-round").inner_text()
    # Collapsing/expanding hides and shows the step's events.
    fix1.locator(".trace-stephead").click()
    assert fix1.locator(".trace-events").is_visible()
    fix1.locator(".trace-stephead").click()
    assert not fix1.locator(".trace-events").is_visible()
    # The extra record row jumps to its trace block, too.
    page.click('#runtabs [data-tab="overview"]')
    page.wait_for_selector('#runlog .runstep[data-trace-step="review · round 2"] .rsname')
    page.click('#runlog .runstep[data-trace-step="review · round 2"] .rsname')
    page.wait_for_function(
        "() => document.querySelector('#runtabs [data-tab=trace]').classList.contains('active')"
        " && [...document.querySelectorAll('#runlog .trace-step')].some(el =>"
        " el.dataset.step === 'review · round 2' && el.open)"
    )


def test_run_log_live_update_and_follow_toggle(page, fabrikant_home):
    """New log lines of a running run appear without a reload; "follow" controls auto-scroll."""
    rid = "20260103T000000Z-uitest-live"
    d = fabrikant_home / "runs" / "uitest"
    log = d / f"{rid}.log"
    log.write_text("".join(f"early {i}\n" for i in range(200)))
    put_run("uitest", {"id": rid, "project": "uitest", "loop": "lint", "status": "running", "steps": []})
    _select_project(page)
    _open_run(page, rid)
    page.wait_for_selector("#runpanel:not(.hidden)")
    page.click('#runtabs [data-tab="log"]')
    page.wait_for_function("document.querySelector('#runlog .runrawlog')?.textContent.includes('early 199')")
    # follow active → scrolled to the end
    assert page.eval_on_selector("#runlog", "el => el.scrollHeight - el.scrollTop - el.clientHeight") < 5
    with log.open("a") as f:
        f.write("LIVE-LINE\n")
    page.wait_for_function(
        "document.querySelector('#runlog .runrawlog').textContent.includes('LIVE-LINE')", timeout=2000
    )
    # follow off → scroll position stays put with new lines
    page.uncheck("#runfollow")
    page.eval_on_selector("#runlog", "el => { el.scrollTop = 0; }")
    with log.open("a") as f:
        f.write("SECOND-LINE\n")
    page.wait_for_function(
        "document.querySelector('#runlog .runrawlog').textContent.includes('SECOND-LINE')", timeout=2000
    )
    assert page.eval_on_selector("#runlog", "el => el.scrollTop") == 0


def test_run_modal_links_the_gate_instead_of_deciding_it(page):
    """A waiting run's modal has no approve or reject button (ADR 0078, "Stage 2: ``step_run``", 5): its action is the
    link to the gate's page in the inbox, where a rejection needs a note."""
    _select_project(page)
    _open_run(page, RUN_ID_APPROVAL)
    page.wait_for_selector("#runpanel:not(.hidden) #runactions a")
    assert page.locator("#runactions button:not([data-act=run-cancel])").count() == 0
    link = page.locator("#runactions a[data-act=run-to-inbox]")
    assert link.get_attribute("href") == f"#/requests/run:{RUN_ID_APPROVAL}?project=uitest"
    link.click()
    page.wait_for_selector("#inbox .inboxdetail [data-act=inbox-reject]")
    assert page.is_hidden("#runpanel")
    assert stored_run(RUN_ID_APPROVAL, "uitest")["status"] == "needs_approval"


def _opacity(page, sel):
    """Visible opacity: product over the ancestor chain (opacity is not inherited
    as a computed value, but a dimmed parent dims its children too)."""
    js = "e => { let o = 1; for (; e; e = e.parentElement) o *= +getComputedStyle(e).opacity; return o; }"
    return float(page.eval_on_selector(sel, js))


def test_disabled_loop_keeps_state_buttons_visible(fabrikant_home, page):
    """Disabled loop: content dimmed, resume/pause stay fully visible
    and clickable; ▶ run is locked. resume re-enables the loop."""
    from fabrikant import pause

    pause.set_state("uitest", "lint", "disabled", actor="test")
    page.reload()
    page.wait_for_selector("#projects .project")
    _select_project(page)
    resume = "#loop-lint button.ghost:has-text('fortsetzen')"
    page.click("#loop-lint details.menu summary")
    assert "disabled" in page.get_attribute("#loop-lint", "class")
    assert _opacity(page, resume) == 1
    assert _opacity(page, "#loop-lint .ldesc") < 1
    assert page.is_disabled("#loop-lint button.run")
    assert page.get_attribute("#loop-lint .runlock", "title") == "Loop deaktiviert — erst ▶ fortsetzen"
    page.click("#loop-lint")  # expand spec: it is dimmed too
    page.wait_for_selector("#loopspec-lint:not(.hidden)")
    assert _opacity(page, "#loopspec-lint") < 1
    page.click("#loop-lint details.menu summary")  # the click on the row closed the menu
    page.click(resume)
    page.wait_for_selector("#loop-lint:not(.disabled)")
    assert pause.effective_state("uitest", "lint") == "active"


def test_project_disabled_run_hint_points_to_project_resume(fabrikant_home, page):
    """Project disabled, loop itself active: the hint on the locked ▶ run
    points to the project header (the loop card then has no resume button)."""
    from fabrikant import pause

    pause.set_state("uitest", None, "disabled", actor="test")
    page.reload()
    page.wait_for_selector("#projects .project")
    _select_project(page)
    assert "disabled" in page.get_attribute("#loop-lint", "class")
    assert page.locator("#loop-lint button.ghost:has-text('fortsetzen')").count() == 0
    assert "Projekt-Kopf" in page.get_attribute("#loop-lint .runlock", "title")


def test_loop_click_opens_spec(page):
    """Clicking a loop expands its spec."""
    _select_project(page)
    spec = page.locator("#loopspec-lint")
    assert spec.get_attribute("class").count("hidden") == 1
    page.click("#loop-lint")
    page.wait_for_selector("#loopspec-lint:not(.hidden)")
    assert "open" in page.get_attribute("#loop-lint", "class")
    # Wait until the spec steps are rendered (async fetch / prefetch).
    page.wait_for_selector("#loopspec-lint .loopspec-step", timeout=5000)
    assert page.locator("#loopspec-lint .loopspec-step").count() >= 1
    assert page.locator("#loopspec-lint").inner_text().count("check") >= 1


def test_loop_spec_is_accordion(page):
    """Only one loop spec open at a time (accordion)."""
    _select_project(page)
    page.click("#loop-lint")
    page.wait_for_selector("#loopspec-lint:not(.hidden)")
    page.click("#loop-test")
    page.wait_for_selector("#loopspec-test:not(.hidden)")
    # lint is closed again, test open.
    assert "hidden" in page.get_attribute("#loopspec-lint", "class")
    assert "open" not in page.get_attribute("#loop-lint", "class")
    assert "hidden" not in page.get_attribute("#loopspec-test", "class")
    assert "open" in page.get_attribute("#loop-test", "class")


def test_open_spec_survives_rerender(page):
    """An open loop spec survives (multiple) re-renders (auto-refresh)."""
    _select_project(page)
    page.click("#loop-lint")
    page.wait_for_selector("#loopspec-lint .loopspec-step", timeout=5000)
    # Simulate multiple parallel/sequential re-renders (5s interval +
    # pollRun refresh), as they occur in real operation.
    for _ in range(4):
        page.evaluate("renderDetail(state.selected)")
        page.wait_for_timeout(60)
    # Spec is still open (not automatically collapsed).
    assert "hidden" not in page.get_attribute("#loopspec-lint", "class")
    assert "open" in page.get_attribute("#loop-lint", "class")
    # And another loop can still be opened (accordion keeps working).
    page.click("#loop-test")
    page.wait_for_selector("#loopspec-test:not(.hidden)")
    page.evaluate("renderDetail(state.selected)")
    page.wait_for_timeout(60)
    assert "hidden" not in page.get_attribute("#loopspec-test", "class")
    assert "hidden" in page.get_attribute("#loopspec-lint", "class")


def test_history_refreshes_while_loop_spec_open(page, fabrikant_home):
    """Run history updates even with an open loop spec (without closing it).

    Regression: with an open spec, auto-refresh skipped the whole
    detail view — a run stayed "running" in the run list although
    it had long been needs_approval (only the run modal showed the real status).
    """
    _select_project(page)
    page.click("#loop-lint")
    page.wait_for_selector("#loopspec-lint .loopspec-step", timeout=5000)
    put_run("uitest", {**RUN_RECORD, "status": "needs_approval"})
    page.evaluate("refresh()")
    page.wait_for_selector(f"#h-list .histrow[data-run='{RUN_ID}'] .badge.needs_approval", timeout=5000)
    assert "hidden" not in page.get_attribute("#loopspec-lint", "class")


def test_specview_has_working_scrollbar(page):
    """The raw-YAML spec view scrolls (max-height + overflow)."""
    _select_project(page)
    page.click("button[data-mode='setup']")
    page.click("#detail button:has-text('spec')")
    page.wait_for_selector("#specview:not(.hidden)")
    page.wait_for_timeout(200)  # YAML load
    box = page.eval_on_selector(
        "#specview", "el => ({sh: el.scrollHeight, ch: el.clientHeight, oy: getComputedStyle(el).overflowY})"
    )
    assert box["oy"] == "auto"
    assert box["sh"] > box["ch"], "spec view should overflow"
    page.eval_on_selector("#specview", "el => { el.scrollTop = 100; }")
    assert page.eval_on_selector("#specview", "el => el.scrollTop") >= 80
    page.evaluate("refresh()")  # the auto-refresh neither closes nor scrolls it
    page.wait_for_timeout(300)
    assert page.eval_on_selector("#specview", "el => el.scrollTop") >= 80


def test_loop_spec_has_working_scrollbar(page):
    """A loop spec with many steps scrolls within its card."""
    _select_project(page)
    page.click("#loop-big")
    page.wait_for_selector("#loopspec-big:not(.hidden)")
    page.wait_for_selector("#loopspec-big .loopspec-step", timeout=5000)  # spec load
    box = page.eval_on_selector(
        "#loopspec-big", "el => ({sh: el.scrollHeight, ch: el.clientHeight, oy: getComputedStyle(el).overflowY})"
    )
    assert box["oy"] == "auto"
    assert box["sh"] > box["ch"], "loop spec (20 steps) should overflow"
    page.eval_on_selector("#loopspec-big", "el => { el.scrollTop = 100; }")
    assert page.eval_on_selector("#loopspec-big", "el => el.scrollTop") >= 80


def _open_history(page):
    _select_project(page)
    page.wait_for_selector("#h-list .histrow")


def _write_filler_runs(n=60):
    """n additional lint runs (December 2025); run 3 carries the note 'needle-run'."""
    for i in range(n):
        rid = f"20251201T{i:06d}Z-lint"
        rec = {**RUN_RECORD, "id": rid, "started": f"2025-12-01T00:{i // 60:02d}:{i % 60:02d}Z"}
        rec["note"] = "needle-run" if i == 3 else "filler"
        put_run("uitest", rec)


def _rows(page):
    return page.locator("#h-list .histrow").count()


def test_history_replaces_recent_runs_section(page):
    """The runs list always stands above the loops (no toggle, no "recent runs")."""
    _open_history(page)
    assert page.locator("#histtoggle").count() == 0
    assert page.locator("#hist").count() == 0
    assert page.eval_on_selector("#histview", "el => el.nextElementSibling.id") == "detail-loops"


def test_history_search_filter_and_load_more(page, fabrikant_home):
    """History: search, status filter and "load more" also reach runs beyond the first page."""
    _write_filler_runs()
    _open_history(page)
    assert _rows(page) == 8  # a short first page, then 20 more each
    for n in (28, 48, 63):  # 60 + 3 fixture runs
        page.click("#h-more")
        page.wait_for_function(f"document.querySelectorAll('#h-list .histrow').length === {n}")
    assert page.locator("#h-more.hidden").count() == 1
    # full text
    page.fill("#h-q", "needle-run")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 1")
    assert "000003Z" in page.get_attribute("#h-list .histrow", "data-run")
    # status + date
    page.fill("#h-q", "")
    page.select_option("#h-status", "needs_approval")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 2")
    page.select_option("#h-status", "")
    page.click(".morefilters summary")
    page.fill("#h-to", "2025-12-31")
    page.wait_for_function("document.querySelector('#h-list .histrow')?.dataset.run.startsWith('20251201')")


def test_history_refresh_keeps_loaded_pages_and_scroll(page, fabrikant_home):
    """Auto-refresh reloads the loaded pages in place instead of resetting to page 1.

    Regression: after "load more", the 5 s refresh reset the list to the first
    page — the list shrank and the scroll position jumped into the specs.
    """
    _write_filler_runs()
    _open_history(page)
    page.click("#h-more")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 28")
    page.eval_on_selector("#detail", "el => { el.scrollTop = el.scrollHeight; }")
    top = page.eval_on_selector("#detail", "el => el.scrollTop")
    # Status change of an already loaded run → must be visible after the refresh.
    rid = "20251201T000050Z-lint"  # on the second page
    put_run("uitest", {**stored_run(rid, "uitest"), "status": "fail"})
    page.evaluate("refresh()")
    page.wait_for_selector(f"#h-list .histrow[data-run='{rid}'] .badge.fail", timeout=5000)
    assert _rows(page) == 28
    assert page.eval_on_selector("#detail", "el => el.scrollTop") == top
    # "load more" correctly continues after the refresh (cursor preserved).
    page.click("#h-more")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 48")


def test_history_filter_survives_rerender(page):
    """A detail re-render (auto-refresh) leaves the history's filter input and list untouched."""
    _open_history(page)
    page.fill("#h-q", "uitest-appr")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 2")
    page.evaluate("refresh()")
    page.wait_for_timeout(300)
    assert page.input_value("#h-q") == "uitest-appr"
    assert _rows(page) == 2


def test_resume_updates_detail_while_loop_spec_open(page):
    """pause → resume updates badge and buttons immediately, even with an open loop spec.

    Regression: with an open loop spec, refresh() skipped the detail render —
    after "resume" the loop stayed paused until a browser reload.
    """
    _select_project(page)
    page.click("#loop-lint")
    page.wait_for_selector("#loopspec-lint .loopspec-step", timeout=5000)
    page.once("dialog", lambda dlg: dlg.accept(""))  # until prompt: empty = unlimited
    page.click("#loop-lint details.menu summary")
    page.click("#loop-lint button:has-text('pausieren')")
    page.wait_for_selector("#loop-lint .statebadge.paused")
    page.click("#loop-lint details.menu summary")
    page.click("#loop-lint button:has-text('fortsetzen')")
    page.wait_for_function("document.querySelector('#loop-lint .statebadge') === null", timeout=30000)
    page.wait_for_selector("#loop-lint button:has-text('pausieren')", state="attached", timeout=30000)
    assert page.locator("#loop-lint button:has-text('pausieren')").count() == 1
    assert "hidden" not in page.get_attribute("#loopspec-lint", "class")


def test_history_list_links_a_waiting_run_to_its_gate_without_a_one_click_decision(page):
    """A needs_approval run in the history has no approve/reject buttons, only the link to its gate's page."""
    _open_history(page)
    row = page.locator(f".histrow[data-run='{RUN_ID_APPROVAL}']")
    assert page.locator(".histrow button").count() == 0
    assert page.locator(".histrow a[data-act=decide]").count() == 2  # the two needs_approval runs
    row.locator("a[data-act=decide]").click()
    page.wait_for_selector("#inbox .inboxdetail [data-act=inbox-reject]")
    assert page.evaluate("location.hash") == f"#/requests/run:{RUN_ID_APPROVAL}?project=uitest"
    assert stored_run(RUN_ID_APPROVAL, "uitest")["status"] == "needs_approval"


def test_history_row_attributes_survive_quotes(page, fabrikant_home):
    """Run ids with quotes stay in the data-* attribute (esc masks quotes)."""
    rid = 'x" data-pwned="1'
    rec = {**RUN_RECORD, "id": rid, "started": "2026-01-03T00:00:00Z"}
    put_run("uitest", rec)
    _open_history(page)
    assert page.locator("#h-list [data-pwned]").count() == 0
    assert page.locator("#h-list .histrow").first.get_attribute("data-run") == rid


def test_left_column_is_accordion_with_many_loops(page):
    """Only the selected project shows loops; inactive ones stay visible, the
    state survives re-renders, and there is no nested scroll."""
    page.evaluate(
        """() => {
            const mk = (n, k) => ({name: n, description: "d", branch: "-", state: {state: "active"},
                pending_approvals: [],
                loops: Array.from({length: k}, (_, i) => ({name: `l${i}`, last: null}))});
            state.projects = [mk("a", 2), mk("b", 12), mk("c", 3)];
            state.selected = "b";
            renderProjects();
        }"""
    )
    assert page.locator("#projects .project").count() == 3
    assert page.locator("#projects .ploop").count() == 12
    assert "2 Loops" in page.locator("#projects .project").nth(0).inner_text()
    assert "3 Loops" in page.locator("#projects .project").nth(2).inner_text()
    # Inactive projects reachable by scrolling the left column and clickable.
    page.locator("#projects .project").nth(2).scroll_into_view_if_needed()
    assert page.locator("#projects .project").nth(2).is_visible()
    for _ in range(3):
        page.evaluate("renderProjects()")
    assert page.locator("#projects .ploop").count() == 12
    # No nested scroll area.
    assert page.eval_on_selector("#projects .ploops", "el => getComputedStyle(el).overflowY") == "visible"
    page.locator("#projects .project").nth(0).click()
    page.wait_for_function("document.querySelectorAll('#projects .ploop').length === 2")  # after the hash change


def _write_failed_run(home, run_id, kind, started, steps=()):
    rec = {"id": run_id, "project": "uitest", "loop": "lint", "status": "fail", "trigger": "manual"}
    rec.update(started=started, finished=started, steps=list(steps))
    if kind:
        rec["failure_kind"] = kind
    put_run("uitest", rec)


def test_history_shows_and_filters_failure_kind(page, fabrikant_home):
    """Failure class (ADR 0035): badge in history and run modal, filter by class; legacy data = unknown."""
    step = {"name": "scan", "type": "shell", "status": "fail", "summary": "exit 127", "failure_kind": "environment"}
    _write_failed_run(fabrikant_home, "20260102T000000Z-uitest-env", "environment", "2026-01-02T00:00:00Z", [step])
    _write_failed_run(fabrikant_home, "20260103T000000Z-uitest-flaky", "transient", "2026-01-03T00:00:00Z")
    _write_failed_run(fabrikant_home, "20260104T000000Z-uitest-legacy", None, "2026-01-04T00:00:00Z")
    _open_history(page)
    page.wait_for_selector("#h-list .histrow[data-run='20260102T000000Z-uitest-env'] .badge.kind.environment")
    assert page.inner_text("#h-list .histrow[data-run='20260104T000000Z-uitest-legacy'] .badge.kind") == "unbekannt"
    assert page.locator(f"#h-list .histrow[data-run='{RUN_ID}'] .badge.kind").count() == 0  # pass: no badge
    page.click(".morefilters summary")
    page.select_option("#h-kind", "transient")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 1")
    assert "uitest-flaky" in page.get_attribute("#h-list .histrow", "data-run")
    page.select_option("#h-kind", "")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length > 1")
    _open_run(page, "20260102T000000Z-uitest-env")
    page.wait_for_selector("#runlog .runmeta .badge.kind.environment")
    assert page.locator("#runlog .runstep .badge.kind.environment").count() == 1


def test_history_and_run_overview_show_who_started_a_run(page, fabrikant_home):
    """Audit fields (ADR 0030): who started a run and through which channel (UI, CLI, MCP), what it retries, who
    approved it — in the history row and the run overview; a run a trigger started shows none of it."""
    mcp_id, ui_id, trig_id = "20260105T000000Z-uitest-mcp", "20260106T000000Z-uitest-ui", "20260107T000000Z-uitest-trig"
    base = {"project": "uitest", "loop": "lint", "status": "pass", "steps": []}
    put_run(
        "uitest",
        {
            **base,
            "id": mcp_id,
            "trigger": "mcp",
            "started": "2026-01-05T00:00:00Z",
            "started_by": "mcp:dom",
            "note": "review of #1734",
            "retry_of": RUN_ID,
            "approved_by": "sameer",
        },
    )
    put_run(
        "uitest", {**base, "id": ui_id, "trigger": "manual", "started": "2026-01-06T00:00:00Z", "started_by": "dom"}
    )
    put_run("uitest", {**base, "id": trig_id, "trigger": "cron", "started": "2026-01-07T00:00:00Z"})
    _open_history(page)
    page.wait_for_selector(f"#h-list .histrow[data-run='{mcp_id}']")
    assert page.inner_text(f"#h-list .histrow[data-run='{mcp_id}'] .histby") == "von dom über MCP"
    assert page.inner_text(f"#h-list .histrow[data-run='{ui_id}'] .histby") == "von dom"
    assert page.locator(f"#h-list .histrow[data-run='{trig_id}'] .histby").count() == 0
    _open_run(page, mcp_id)
    page.wait_for_selector("#runlog .runorigin")
    labels = page.locator("#runlog .runorigin .appr-k").all_inner_texts()
    assert labels == ["gestartet von", "Notiz", "Retry von", "freigegeben von"]
    origin = page.inner_text("#runlog .runorigin")
    for value in ("dom über MCP", "review of #1734", RUN_ID, "sameer"):
        assert value in origin
    page.click("#runclose")
    _open_run(page, trig_id)
    page.wait_for_selector("#runlog .runmeta")
    assert page.locator("#runlog .runorigin").count() == 0


def test_run_actor_parses_channels(page):
    """runActor: known channel prefixes split off, a bare channel name (local MCP profile stores ``mcp``) is the
    channel without a user, anything else (incl. ``chat:…`` or a colon in a bare name) is the user."""
    got = page.evaluate(
        """() => ["mcp:dom", "cli:alice", "mcp", "chat:bob", "dom", "x:y", "", null]
            .map((s) => runActor(s))"""
    )
    assert got == [
        {"who": "dom", "via": "mcp"},
        {"who": "alice", "via": "cli"},
        {"who": "", "via": "mcp"},
        {"who": "chat:bob", "via": ""},
        {"who": "dom", "via": ""},
        {"who": "x:y", "via": ""},
        None,
        None,
    ]


def test_run_origin_renders_effective_sandbox_step_images(page):
    """Run details show the distinct images the loop's steps used, falling back to the base image."""
    html = page.evaluate(
        """() => formatRunOrigin({
            sandbox: {
                enabled: true,
                image: "node@sha256:aaa",
                step_images: ["node@sha256:aaa", "godot@sha256:bbb", "godot@sha256:bbb"],
            },
            sandbox_image: "node@sha256:aaa",
        })"""
    )
    assert "node@sha256:aaa" in html and "godot@sha256:bbb" in html
    assert html.count("godot@sha256:bbb") == 1
    fallback = page.evaluate(
        """() => formatRunOrigin({
            sandbox: {enabled: true, image: "node@sha256:aaa"},
            sandbox_image: "node@sha256:aaa",
        })"""
    )
    assert "node@sha256:aaa" in fallback
    assert "node@sha256:aaa" in page.evaluate("""() => formatRunOrigin({sandbox_image: "node@sha256:aaa"})""")
    assert (
        page.evaluate("""() => formatRunOrigin({sandbox: {enabled: false, step_images: ["node@sha256:aaa"]}})""") == ""
    )


def test_history_and_trace_label_local_mcp_runs_as_channel(page, fabrikant_home):
    """A run the local MCP profile started stores the bare ``mcp`` (no user): history row and trace say "über MCP",
    not "von mcp"; a hosted MCP run's trace start line names the user and the channel."""
    from fabrikant import sessionlog

    local_id, hosted_id = "20260108T000000Z-uitest-mcplocal", "20260109T000000Z-uitest-mcphosted"
    base = {"project": "uitest", "loop": "lint", "status": "pass", "steps": [], "trigger": "mcp"}
    put_run("uitest", {**base, "id": local_id, "started": "2026-01-08T00:00:00Z", "started_by": "mcp"})
    put_run("uitest", {**base, "id": hosted_id, "started": "2026-01-09T00:00:00Z", "started_by": "mcp:dom"})
    for run_id in (local_id, hosted_id):
        lg = sessionlog.SessionLog(run_id, "uitest", "lint")
        lg.start()
        lg.finish("pass")
    _open_history(page)
    page.wait_for_selector(f"#h-list .histrow[data-run='{local_id}']")
    assert page.inner_text(f"#h-list .histrow[data-run='{local_id}'] .histby") == "über MCP"
    for run_id, want in ((local_id, "über MCP"), (hosted_id, "von dom über MCP")):
        _open_run(page, run_id)
        page.wait_for_selector("#runpanel:not(.hidden)")
        page.click('#runtabs [data-tab="trace"]')
        page.wait_for_selector("#runlog .trace-runstart")
        line = page.inner_text("#runlog .trace-runstart")
        assert line.endswith(f"· {want}"), line
        page.click("#runclose")
    _open_run(page, local_id)
    page.wait_for_selector("#runlog .runorigin")
    assert "über MCP" in page.inner_text("#runlog .runorigin")


# ---- XSS regression (issue #268): no inline handlers, names in data-* ----

# No `name:` field → project name = filename stem (spec_sources.default_name),
# so the special characters in the name come from the filename.
_XSS_SPEC = """\
description: "XSS regression test"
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
def xss_home(tmp_path, monkeypatch):
    """Isolated FABRIKANT_HOME with two projects whose names contain quotes
    and < > (project name = filename stem, ADR 0047)."""
    home = tmp_path / "xss_home"
    (home / "projects").mkdir(parents=True)
    (home / "runs").mkdir(parents=True)
    spec = _XSS_SPEC.replace("__ROOT__", str(home))
    (home / "projects" / f"{XSS_PROJECT}.fabrikant.yaml").write_text(spec, encoding="utf-8")
    (home / "projects" / f"{XSS_BREAKOUT}.fabrikant.yaml").write_text(spec, encoding="utf-8")
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    monkeypatch.setattr(config, "STATE_DIR", home / "state")
    return home


@pytest.fixture
def xss_page(xss_home, live_server):
    """Chromium page on the UI with the XSS test projects."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 560})
        pg.goto(live_server())
        pg.wait_for_selector("#projects .project")
        yield pg
        browser.close()


def _find_project(page, name):
    """Find the project element via dataset.name (a CSS selector would fail on
    the quotes in the name)."""
    return page.evaluate(
        """(n) => {
            const el = [...document.querySelectorAll('#projects .project')]
                .find((e) => e.dataset.name === n);
            return el ? { name: el.dataset.name, text: el.querySelector('.pname').textContent } : null;
        }""",
        name,
    )


def test_xss_quoted_names_render_clickable_no_exec(xss_page):
    """Names with ' " < are rendered, are clickable and execute no code.

    Regression protection for issue #268: if the values were embedded in inline handlers
    (onclick="selectProject('…')"), XSS_BREAKOUT would be a code-injection
    vector. Via data-* + delegation they stay harmless."""
    page = xss_page
    # Both projects are in the list.
    assert page.locator("#projects .project").count() == 2
    # dataset.name returns the raw value — the values are data, not code.
    proj = _find_project(page, XSS_PROJECT)
    assert proj is not None
    assert proj["name"] == XSS_PROJECT
    # The name is rendered as text (the < creates no element).
    assert proj["text"].startswith(XSS_PROJECT)
    # The breakout name is likewise only data (not code).
    assert _find_project(page, XSS_BREAKOUT)["name"] == XSS_BREAKOUT
    # Click selects the project → detail view shows the loop.
    page.evaluate(
        """(n) => {
            const el = [...document.querySelectorAll('#projects .project')]
                .find((e) => e.dataset.name === n);
            el.click();
        }""",
        XSS_PROJECT,
    )
    page.wait_for_selector("#detail .loop")
    assert page.evaluate("state.selected") == XSS_PROJECT
    # No code was executed (it would have been with an inline handler + breakout name).
    assert page.evaluate("window.__pwned") is None


def test_dashboard_is_a_top_level_view_with_charts_and_a_searchable_table(page):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.click("#navdashboard")
    page.select_option("#dash-range", "all")
    page.wait_for_selector("#dash-status")
    assert page.is_hidden("#projects") and page.is_hidden("#detail")
    assert page.locator("#dashboard canvas").count() == 7
    assert page.evaluate("dash.charts.length") == 7
    assert page.locator(".dashtile").count() == 6

    page.fill("#dash-search", "no-such-loop")
    assert page.locator(".dashtable tbody tr").inner_text().strip() == "Kein Loop passt zur Suche."
    page.fill("#dash-search", "uitest")
    assert page.locator(".dashtable tbody tr").count() >= 1
    page.click(".dashtable button[data-key='loop']")
    assert "▼" in page.locator(".dashtable button[data-key='loop']").inner_text()

    page.click("#navprojects")
    page.wait_for_selector("#dashboard", state="hidden")
    assert page.is_visible("#projects")
    assert page.evaluate("dash.charts.length") == 0
    assert not errors


# Issue #397: an approved run that waits for a free slot (status needs_approval + approval_queued) is decided.
RUN_ID_QUEUED_RESUME = "20260104T000000Z-uitest-queued"
RUN_RECORD_QUEUED_RESUME = {
    **RUN_RECORD_APPROVAL,
    "id": RUN_ID_QUEUED_RESUME,
    "started": "2026-01-04T00:00:00Z",
    "approved_by": "anna",
    "approval_queued": "2026-01-04T00:05:00",
}


def test_card_and_run_list_show_an_approved_queued_run_as_waiting_for_a_slot(page):
    """Not counted as awaiting approval on the card (still 2), but a separate badge with its place in line; the run
    list labels it, offers no decision, and the run modal says who approved it and what it waits for, offering only
    cancelling the waiting run (ADR 0098)."""
    put_run("uitest", RUN_RECORD_QUEUED_RESUME)
    page.reload()
    page.wait_for_selector("#projects .project .queuedbadge")
    assert page.locator("#projects .project a.apprbadge").inner_text().strip() == "⏸ 2"
    queued = page.locator("#projects .project .queuedbadge")
    assert queued.inner_text().strip() == "⏳ 1"
    title = queued.get_attribute("title")
    assert "develop: uitest 0/3" in title and "Platz 1 von 1" in title
    _select_project(page)
    row = page.locator(f"#h-list .histrow[data-run='{RUN_ID_QUEUED_RESUME}']")
    row.locator(".badge.approval_queued").wait_for()
    assert "freigegeben, wartet auf Slot" in row.inner_text()
    assert row.locator("a[data-act=decide]").count() == 0
    assert page.locator("#h-list a[data-act=decide]").count() == 2  # the two runs that really await a human
    page.select_option("#h-status", "needs_approval")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 2")
    page.select_option("#h-status", "approval_queued")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 1")
    _open_run(page, RUN_ID_QUEUED_RESUME)
    page.wait_for_selector("#runpanel:not(.hidden) .queuedresume")
    box = page.inner_text("#runlog .queuedresume")
    assert "anna" in box and "Platz 1 von 1" in box
    assert page.inner_text("#runstatus") == "freigegeben, wartet auf Slot"
    assert page.locator("#runactions [data-act=run-cancel]").count() == 1
    assert page.locator("#runactions button:not([data-act=run-cancel]), #runactions a").count() == 0
