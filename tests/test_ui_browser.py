"""Browser-Tests (Playwright/Chromium) für die fabrikant-UI.

Startet einen isolierten fabrikant-HTTP-Server (eigene FABRIKANT_HOME mit Test-Spec +
Fake-Run) und prüft die interaktiven UI-Verhalten, die in den letzten Iterationen
repariert wurden:

- Projekt-Detail-View ist scrollbar (kein "blockiert" durch das Chat-Panel)
- Chat-Panel deckt Detail-Content nicht ab (Content scrollt darüber hinaus)
- Run-Panel ist ein Modal, das über dem Chat liegt (z-index)
- Run-Log ist scrollbar
- Loops sind klickbar → Spec klappt auf
- Akkordeon: nur eine Loop-Spec gleichzeitig offen
- Spec-Views (raw YAML + Loop-Spec) haben funktionierende Scrollbars

Laufzeit: ~10-20 s (Browser-Start + Interaktion). Mit `-m "not browser"`
ausblendbar, falls kein Chromium installiert ist.
"""

from __future__ import annotations

import json

import pytest
from helpers import put_run, stored_run

from fabrikant import config

pytestmark = pytest.mark.browser

# Test-Projekt: 4 Loops (genug Content, damit die Detail-View bei kleiner
# Viewport-Höhe überläuft) + ein Loop mit vielen Steps (für Loop-Spec-Scroll).
SPEC_YAML = """\
name: uitest
description: "UI-Browser-Testprojekt"
root: __ROOT__
repo:
  branch: main
loops:
  lint:
    description: "Lint-Loop"
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: "check", cmd: "echo lint"}
  test:
    description: "Test-Loop"
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: "run-tests", cmd: "echo test", timeout: 60}
  develop:
    description: "Develop-Loop"
    triggers:
      - {type: manual}
    steps:
      - {type: git, name: "prepare", action: "prepare"}
      - {type: agent, name: "changes", backend: "opencode", prompt_file: "p.md", timeout: 3600}
      - {type: shell, name: "checks", cmd: "echo checks", timeout: 1800}
      - {type: pr, name: "pr", base: "main", title: "t", approval: true}
  big:
    description: "Loop mit vielen Steps (für Scroll-Test)"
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
# Zweiter Run im Status needs_approval → testet die Approval-Buttons im Modal.
RUN_ID_APPROVAL = "20260102T000000Z-uitest-appr"
RUN_RECORD_APPROVAL = {
    "id": RUN_ID_APPROVAL,
    "project": "uitest",
    "loop": "develop",
    "status": "needs_approval",
    "trigger": "manual",
    "started": "2026-01-02T00:00:00Z",
    "waiting_step": "pr",
    "approval": {"what": "PR öffnen", "tier": 2},
    "steps": [
        {"name": "prepare", "type": "git", "status": "pass", "summary": "ok", "duration_s": 1.0},
    ],
}
# Älterer needs_approval-Run → testet die Sortierung (neueste zuerst) der
# Freigabe-Liste im Projekt-View.
RUN_ID_APPROVAL_OLD = "20260101T120000Z-uitest-appr-old"
RUN_RECORD_APPROVAL_OLD = {
    "id": RUN_ID_APPROVAL_OLD,
    "project": "uitest",
    "loop": "lint",
    "status": "needs_approval",
    "trigger": "manual",
    "started": "2026-01-01T12:00:00Z",
    "waiting_step": "check",
    "approval": {"what": "Shell-Befehl: echo alt", "tier": 1},
    "steps": [],
}
# 12 Steps mit je langem Output → Run-Log überläuft die Modal-Höhe (Scroll-Test).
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
# Letzter Run einer erschöpften Retry-Kette („Abgelegt“-Liste, ADR 0036).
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

# XSS-Regression (Issue #268): Namen mit Anführungszeichen und < > müssen
# gerendert, klickbar und code-frei sein. XSS_PROJECT deckt alle drei
# Sonderzeichen ab; XSS_BREAKOUT wäre in einem Inline-Handler
# (onclick="selectProject('…')") ein Code-Injection-Vektor.
XSS_PROJECT = "a'b\"c<d"
XSS_BREAKOUT = "x');window.__pwned=1;('"


@pytest.fixture
def fabrikant_home(tmp_path, monkeypatch):
    """Isolierte FABRIKANT_HOME mit Test-Spec + Fake-Run (toucht echte Daten nicht)."""
    home = tmp_path / "fabrikant_home"
    (home / "projects").mkdir(parents=True)
    (home / "runs" / "uitest").mkdir(parents=True)
    (home / "projects" / "uitest.fabrikant.yaml").write_text(SPEC_YAML.replace("__ROOT__", str(home)))
    # The develop loop's prompt_file must exist next to the spec: load refuses a missing one (ADR 0075 stage 2).
    (home / "projects" / "p.md").write_text("UI test prompt\n")
    # Rohes Log des Fake-Runs → Test für den Log-Toggle im Run-Panel.
    (home / "runs" / "uitest" / f"{RUN_ID}.log").write_text(
        "[00:00:00] run start\n[00:00:01] step check: ok\n[00:00:05] run done\n", encoding="utf-8"
    )
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    monkeypatch.setattr(config, "STATE_DIR", home / "state")  # pause/resume-Tests
    for record in (RUN_RECORD, RUN_RECORD_APPROVAL, RUN_RECORD_APPROVAL_OLD):
        put_run("uitest", record)
    return home


@pytest.fixture
def fabrikant_url(fabrikant_home, live_server):
    """fabrikant-HTTP-Server auf einem freien Port (ohne Scheduler)."""
    return live_server()


@pytest.fixture
def page(fabrikant_url):
    """Chromium-Seite auf der UI (kleiner Viewport, damit Content überläuft;
    Browser-Sprache auf de-DE gepinnt, da die Assertions deutsche UI-Strings
    erwarten; i18n-Verhalten testet test_i18n_browser.py)."""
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
    """Run-Modal über die Runs-Liste (Historie) am Ende des Detail-Views öffnen."""
    page.click(f"#h-list .histrow[data-run='{run_id}'] .histmain")


def _open_chat(page):
    page.click("#chattoggle")
    page.wait_for_selector("#chatpanel:not(.hidden)")


def _zindex(page, sel):
    return int(page.eval_on_selector(sel, "el => getComputedStyle(el).zIndex"))


def test_project_view_shows_approval_count_badge(page):
    """Der Projekt-View zeigt die Anzahl offener Freigabe-Anfragen als Badge."""
    badge = page.locator("#projects .project .apprbadge")
    assert badge.count() == 1
    assert "2" in badge.inner_text()


def test_approval_badge_opens_inbox_filtered_by_project(page):
    """Badge-Klick öffnet den Freigaben-Eingang, gefiltert aufs Projekt — ohne das
    Projekt auszuwählen (innerstes data-act gewinnt)."""
    assert page.evaluate("state.selected") is None
    page.click("#projects .apprbadge")
    page.wait_for_selector("#inbox:not(.hidden) .inboxrow")
    assert page.evaluate("state.selected") is None, "Badge-Klick darf das Projekt nicht auswählen"
    assert page.evaluate("location.hash") == "#/requests?project=uitest"
    assert page.is_hidden("#projects") and page.is_hidden("#detail")
    assert page.eval_on_selector("#inbox-project", "el => el.value") == "uitest"
    rows = page.locator("#inbox .inboxrow")
    assert rows.count() == 2
    # Älteste zuerst (Standard-Sortierung): der 2026-01-01-Run vor dem 2026-01-02-Run.
    assert rows.nth(0).get_attribute("data-id") == f"run:{RUN_ID_APPROVAL_OLD}"
    assert rows.nth(1).get_attribute("data-id") == f"run:{RUN_ID_APPROVAL}"
    # Zurück zur Projektansicht über die Kopfleiste.
    page.click("#navprojects")
    page.wait_for_selector("#projects:not(.hidden) .project")
    assert page.is_hidden("#inbox")


def test_inbox_item_opens_detail_with_reason_and_run_modal(page):
    """Klick auf einen Eintrag öffnet die Detailseite mit dem Approval-Kontext (was/warum)
    und den Freigabe-Buttons; „Run-Log öffnen“ öffnet das Run-Modal wie bisher."""
    page.click("#inboxlink")
    page.click(f"#inbox .inboxrow[data-id='run:{RUN_ID_APPROVAL}']")
    page.wait_for_selector("#inbox .inboxdetail .runapproval")
    assert page.evaluate("location.hash") == f"#/requests/run:{RUN_ID_APPROVAL}?project=uitest"
    assert "PR öffnen" in page.inner_text("#inbox .runapproval")
    assert page.locator("#inbox [data-act=inbox-approve]").count() == 1
    assert page.locator("#inbox [data-act=inbox-reject]").count() == 1
    page.click("#inbox [data-act=inbox-run]")
    page.wait_for_selector("#runpanel:not(.hidden)")
    page.wait_for_function("document.querySelector('#runstatus').dataset.status === 'needs_approval'")
    # The run modal decides nothing itself: it links to where the gate is decided (ADR 0078 stage 2).
    assert page.locator("#runactions button").count() == 0
    assert page.locator("#runactions a[data-act=run-to-inbox]").count() == 1


def test_inbox_list_survives_refresh(page):
    """Die Inbox-Liste überlebt Auto-Refreshes; die Filterleiste bleibt dabei stehen."""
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
    """Ein Eintrag mit nicht-string `requested_at` bricht die Inbox-Liste nicht ab."""
    html = page.evaluate(
        """() => inboxRowHtml({kind: "run_gate", id: "run:r1", project: "p", loop: "develop", requested_at: 42,
                               step: "", reason: "", summary: "x", requested_by: ""})"""
    )
    assert 'class="inboxrow"' in html


def test_shelved_list_shows_exhausted_chain_with_actions(page, fabrikant_home):
    """ADR 0036: Erschöpfte Kette als „Abgelegt“-Badge in der Projekt-Liste; Badge-Klick
    zeigt Klasse, letzten Fehler, Versuchszahl und die Aktionen *jetzt erneut* /
    *verwerfen* (analog Freigaben)."""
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
    page.click("#projects .shelvedbadge")  # Projekt wählen o. ä. muss nicht sein (stopPropagation)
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
    """Die Projekt-Detail-View muss scrollen, wenn der Content überläuft."""
    _select_project(page)
    box = page.eval_on_selector(
        "#detail", "el => ({sh: el.scrollHeight, ch: el.clientHeight, oy: getComputedStyle(el).overflowY})"
    )
    assert box["oy"] == "auto"
    assert box["sh"] > box["ch"], f"Detail-View sollte überlaufen (sh={box['sh']}, ch={box['ch']})"
    # Scrollen funktioniert: scrollTop lässt sich setzen und bleibt.
    page.eval_on_selector("#detail", "el => { el.scrollTop = 120; }")
    assert page.eval_on_selector("#detail", "el => el.scrollTop") >= 100


def test_chat_does_not_block_detail_content(page):
    """Mit offenem Chat kann der Detail-Content darüber hinaus gescrollt werden."""
    _select_project(page)
    _open_chat(page)
    assert "chat-open" in page.get_attribute("body", "class")
    # Padding-bottom kompensiert die Chat-Höhe → Content scrollt über das Panel.
    pad = page.eval_on_selector("#detail", "el => parseInt(getComputedStyle(el).paddingBottom)")
    assert pad >= 340, f"padding-bottom sollte Chat-Höhe kompensieren (ist {pad})"
    # Letzten Loop nach oben scrollen → er liegt dann über dem Chat-Panel.
    page.eval_on_selector("#detail", "el => { el.scrollTop = el.scrollHeight; }")
    big = page.locator("#loop-big")
    assert big.is_visible()
    r = big.bounding_box()
    chat_top = page.eval_on_selector("#chatpanel", "el => el.getBoundingClientRect().top")
    assert r["y"] + r["height"] <= chat_top + 1, "Letzter Loop muss über dem Chat-Panel liegen"


def test_run_panel_is_modal_above_chat(page):
    """Run-Panel ist ein Modal mit höherem z-index als das Chat-Panel."""
    _select_project(page)
    _open_chat(page)
    _open_run(page, RUN_ID)
    page.wait_for_selector("#runpanel:not(.hidden)")
    assert _zindex(page, "#runpanel") > _zindex(page, "#chatpanel")
    # Backdrop ist sichtbar und liegt über dem Chat.
    assert page.locator("#runbackdrop").is_visible()
    assert _zindex(page, "#runbackdrop") > _zindex(page, "#chatpanel")
    # Element in der Mitte des Run-Panels gehört zum Run-Panel (nicht zum Chat).
    mid = page.eval_on_selector(
        "#runpanel",
        "el => { const r = el.getBoundingClientRect(); "
        "const t = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2); "
        "return t ? (t.closest('#runpanel') !== null) : false; }",
    )
    assert mid, "Mitte des Run-Panels muss vom Run-Panel belegt sein (nicht vom Chat)"


def test_run_log_is_scrollable(page):
    """Das Run-Log scrollt, wenn der Output lang ist."""
    _select_project(page)
    _open_run(page, RUN_ID)
    page.wait_for_selector("#runpanel:not(.hidden)")
    box = page.eval_on_selector(
        "#runlog", "el => ({sh: el.scrollHeight, ch: el.clientHeight, oy: getComputedStyle(el).overflowY})"
    )
    assert box["oy"] == "auto"
    assert box["sh"] > box["ch"], "Run-Log sollte überlaufen"
    page.eval_on_selector("#runlog", "el => { el.scrollTop = 200; }")
    assert page.eval_on_selector("#runlog", "el => el.scrollTop") >= 150


def test_run_modal_tabs_log_and_transcript(page):
    """Tabs Übersicht/Log/Transkript: Log kommt per SSE, Übersicht ist der Default."""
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


def test_run_modal_trace_tab(page, fabrikant_home):
    """#128: Trace-Tab zeigt die chronologische Step-Timeline aus dem Session-Log:
    Step-Header (Status, Dauer, Usage), Agent-Events als Drill-down, Artefakt-Liste."""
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
    # Agent-Events als (collapsed) Drill-down
    assert page.locator("#runlog .trace-event").count() == 3
    assert page.locator("#runlog .trace-event-tool_call").count() == 1
    # Tool-Calls mit der Zeit des Aufrufs (nicht der Event-Schreibzeit, cf. Issue #252)
    tool_head = page.eval_on_selector("#runlog .trace-event-tool_call summary", "el => el.textContent")
    assert "2001-01-01T00:00:00+00:00" in tool_head
    # Artefakt-Liste
    assert page.locator("#runlog .trace-artifact").count() == 1
    assert "/tmp/report.md" in page.eval_on_selector("#runlog .trace-artifact", "el => el.textContent")


def test_run_log_live_update_and_follow_toggle(page, fabrikant_home):
    """Neue Log-Zeilen eines laufenden Runs erscheinen ohne Reload; „folgen“ steuert Auto-Scroll."""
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
    # folgen aktiv → ans Ende gescrollt
    assert page.eval_on_selector("#runlog", "el => el.scrollHeight - el.scrollTop - el.clientHeight") < 5
    with log.open("a") as f:
        f.write("LIVE-LINE\n")
    page.wait_for_function(
        "document.querySelector('#runlog .runrawlog').textContent.includes('LIVE-LINE')", timeout=2000
    )
    # folgen aus → Scrollposition bleibt bei neuen Zeilen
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
    assert page.locator("#runactions button").count() == 0
    link = page.locator("#runactions a[data-act=run-to-inbox]")
    assert link.get_attribute("href") == f"#/requests/run:{RUN_ID_APPROVAL}?project=uitest"
    link.click()
    page.wait_for_selector("#inbox .inboxdetail [data-act=inbox-reject]")
    assert page.is_hidden("#runpanel")
    assert stored_run(RUN_ID_APPROVAL, "uitest")["status"] == "needs_approval"


def _opacity(page, sel):
    """Sichtbare Opazität: Produkt über die Ahnen-Kette (opacity vererbt sich
    nicht als Computed Value, ein abgeblendeter Parent blendet aber mit ab)."""
    js = "e => { let o = 1; for (; e; e = e.parentElement) o *= +getComputedStyle(e).opacity; return o; }"
    return float(page.eval_on_selector(sel, js))


def test_disabled_loop_keeps_state_buttons_visible(fabrikant_home, page):
    """Deaktivierter Loop: Inhalt abgeblendet, resume/pause bleiben voll sichtbar
    und klickbar; ▶ run ist gesperrt. resume aktiviert den Loop wieder."""
    from fabrikant import pause

    pause.set_state("uitest", "lint", "disabled", actor="test")
    page.reload()
    page.wait_for_selector("#projects .project")
    _select_project(page)
    resume = "#loop-lint button.ghost:has-text('fortsetzen')"
    assert "disabled" in page.get_attribute("#loop-lint", "class")
    assert _opacity(page, resume) == 1
    assert _opacity(page, "#loop-lint .ldesc") < 1
    assert page.is_disabled("#loop-lint button.run")
    assert page.get_attribute("#loop-lint .runlock", "title") == "Loop deaktiviert — erst ▶ fortsetzen"
    page.click("#loop-lint")  # Spec aufklappen: auch sie wird abgeblendet
    page.wait_for_selector("#loopspec-lint:not(.hidden)")
    assert _opacity(page, "#loopspec-lint") < 1
    page.click(resume)
    page.wait_for_selector("#loop-lint:not(.disabled)")
    assert pause.effective_state("uitest", "lint") == "active"


def test_project_disabled_run_hint_points_to_project_resume(fabrikant_home, page):
    """Projekt deaktiviert, Loop selbst aktiv: der Hinweis am gesperrten ▶ run
    verweist auf den Projekt-Kopf (die Loop-Karte hat dann keinen resume-Button)."""
    from fabrikant import pause

    pause.set_state("uitest", None, "disabled", actor="test")
    page.reload()
    page.wait_for_selector("#projects .project")
    _select_project(page)
    assert "disabled" in page.get_attribute("#loop-lint", "class")
    assert page.locator("#loop-lint button.ghost:has-text('fortsetzen')").count() == 0
    assert "Projekt-Kopf" in page.get_attribute("#loop-lint .runlock", "title")


def test_loop_click_opens_spec(page):
    """Klick auf einen Loop klappt seine Spec auf."""
    _select_project(page)
    spec = page.locator("#loopspec-lint")
    assert spec.get_attribute("class").count("hidden") == 1
    page.click("#loop-lint")
    page.wait_for_selector("#loopspec-lint:not(.hidden)")
    assert "open" in page.get_attribute("#loop-lint", "class")
    # Warten, bis die Spec-Steps gerendert sind (async Fetch / Pre-Fetch).
    page.wait_for_selector("#loopspec-lint .loopspec-step", timeout=5000)
    assert page.locator("#loopspec-lint .loopspec-step").count() >= 1
    assert page.locator("#loopspec-lint").inner_text().count("check") >= 1


def test_loop_spec_is_accordion(page):
    """Nur eine Loop-Spec gleichzeitig offen (Akkordeon)."""
    _select_project(page)
    page.click("#loop-lint")
    page.wait_for_selector("#loopspec-lint:not(.hidden)")
    page.click("#loop-test")
    page.wait_for_selector("#loopspec-test:not(.hidden)")
    # lint ist wieder geschlossen, test offen.
    assert "hidden" in page.get_attribute("#loopspec-lint", "class")
    assert "open" not in page.get_attribute("#loop-lint", "class")
    assert "hidden" not in page.get_attribute("#loopspec-test", "class")
    assert "open" in page.get_attribute("#loop-test", "class")


def test_open_spec_survives_rerender(page):
    """Eine offene Loop-Spec überlebt (auch mehrere) Re-Renders (Auto-Refresh)."""
    _select_project(page)
    page.click("#loop-lint")
    page.wait_for_selector("#loopspec-lint .loopspec-step", timeout=5000)
    # Mehrere parallele/sequenzielle Re-Renders simulieren (5s-Interval +
    # pollRun-Refresh), wie sie im echten Betrieb auftreten.
    for _ in range(4):
        page.evaluate("renderDetail(state.selected)")
        page.wait_for_timeout(60)
    # Spec ist weiterhin offen (nicht automatisch kollabiert).
    assert "hidden" not in page.get_attribute("#loopspec-lint", "class")
    assert "open" in page.get_attribute("#loop-lint", "class")
    # Und ein anderer Loop lässt sich weiterhin öffnen (Akkordeon bleibt funktionsfähig).
    page.click("#loop-test")
    page.wait_for_selector("#loopspec-test:not(.hidden)")
    page.evaluate("renderDetail(state.selected)")
    page.wait_for_timeout(60)
    assert "hidden" not in page.get_attribute("#loopspec-test", "class")
    assert "hidden" in page.get_attribute("#loopspec-lint", "class")


def test_history_refreshes_while_loop_spec_open(page, fabrikant_home):
    """Run-History aktualisiert sich auch bei offener Loop-Spec (ohne sie zu schließen).

    Regression: Der Auto-Refresh übersprang bei offener Spec den ganzen
    Detail-View — ein Run stand in der Run-Liste weiter auf "running", obwohl
    er längst needs_approval war (erst das Run-Modal zeigte den echten Status).
    """
    _select_project(page)
    page.click("#loop-lint")
    page.wait_for_selector("#loopspec-lint .loopspec-step", timeout=5000)
    put_run("uitest", {**RUN_RECORD, "status": "needs_approval"})
    page.evaluate("refresh()")
    page.wait_for_selector(f"#h-list .histrow[data-run='{RUN_ID}'] .badge.needs_approval", timeout=5000)
    assert "hidden" not in page.get_attribute("#loopspec-lint", "class")


def test_specview_has_working_scrollbar(page):
    """Die raw-YAML-Spec-View scrollt (max-height + overflow)."""
    _select_project(page)
    page.click("#detail button:has-text('spec')")
    page.wait_for_selector("#specview:not(.hidden)")
    page.wait_for_timeout(200)  # YAML-Load
    box = page.eval_on_selector(
        "#specview", "el => ({sh: el.scrollHeight, ch: el.clientHeight, oy: getComputedStyle(el).overflowY})"
    )
    assert box["oy"] == "auto"
    assert box["sh"] > box["ch"], "Spec-View sollte überlaufen"
    page.eval_on_selector("#specview", "el => { el.scrollTop = 100; }")
    assert page.eval_on_selector("#specview", "el => el.scrollTop") >= 80


def test_loop_spec_has_working_scrollbar(page):
    """Eine Loop-Spec mit vielen Steps scrollt innerhalb ihrer Karte."""
    _select_project(page)
    page.click("#loop-big")
    page.wait_for_selector("#loopspec-big:not(.hidden)")
    page.wait_for_selector("#loopspec-big .loopspec-step", timeout=5000)  # Spec-Load
    box = page.eval_on_selector(
        "#loopspec-big", "el => ({sh: el.scrollHeight, ch: el.clientHeight, oy: getComputedStyle(el).overflowY})"
    )
    assert box["oy"] == "auto"
    assert box["sh"] > box["ch"], "Loop-Spec (20 Steps) sollte überlaufen"
    page.eval_on_selector("#loopspec-big", "el => { el.scrollTop = 100; }")
    assert page.eval_on_selector("#loopspec-big", "el => el.scrollTop") >= 80


def _open_history(page):
    _select_project(page)
    page.wait_for_selector("#h-list .histrow")


def _write_filler_runs(n=60):
    """n zusätzliche lint-Runs (Dezember 2025); Run 3 trägt die Notiz 'needle-run'."""
    for i in range(n):
        rid = f"20251201T{i:06d}Z-lint"
        rec = {**RUN_RECORD, "id": rid, "started": f"2025-12-01T00:{i // 60:02d}:{i % 60:02d}Z"}
        rec["note"] = "needle-run" if i == 3 else "filler"
        put_run("uitest", rec)


def _rows(page):
    return page.locator("#h-list .histrow").count()


def test_history_replaces_recent_runs_section(page):
    """Die Runs-Liste steht immer am Ende des Detail-Views (kein Toggle, kein "letzte Runs")."""
    _open_history(page)
    assert page.locator("#histtoggle").count() == 0
    assert page.locator("#hist").count() == 0
    is_last = page.eval_on_selector("#histview", "el => el.parentElement.lastElementChild === el")
    assert is_last


def test_history_search_filter_and_load_more(page, fabrikant_home):
    """Historie: Suche, Status-Filter und "mehr laden" erreichen auch Runs jenseits der ersten Seite."""
    _write_filler_runs()
    _open_history(page)
    assert _rows(page) == 20
    for n in (40, 60, 63):  # 60 + 3 Fixture-Runs
        page.click("#h-more")
        page.wait_for_function(f"document.querySelectorAll('#h-list .histrow').length === {n}")
    assert page.locator("#h-more.hidden").count() == 1
    # Volltext
    page.fill("#h-q", "needle-run")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 1")
    assert "000003Z" in page.inner_text("#h-list")
    # Status + Datum
    page.fill("#h-q", "")
    page.select_option("#h-status", "needs_approval")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 2")
    page.select_option("#h-status", "")
    page.fill("#h-to", "2025-12-31")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 20")


def test_history_refresh_keeps_loaded_pages_and_scroll(page, fabrikant_home):
    """Auto-Refresh lädt die geladenen Seiten in-place nach statt auf Seite 1 zurückzusetzen.

    Regression: Nach "mehr laden" setzte der 5-s-Refresh die Liste auf die erste
    Seite zurück — die Liste schrumpfte und die Scroll-Position sprang in die Specs.
    """
    _write_filler_runs()
    _open_history(page)
    page.click("#h-more")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 40")
    page.eval_on_selector("#detail", "el => { el.scrollTop = el.scrollHeight; }")
    top = page.eval_on_selector("#detail", "el => el.scrollTop")
    # Statusänderung eines bereits geladenen Runs → muss nach dem Refresh sichtbar sein.
    rid = "20251201T000050Z-lint"
    put_run("uitest", {**stored_run(rid, "uitest"), "status": "fail"})
    page.evaluate("refresh()")
    page.wait_for_selector(f"#h-list .histrow[data-run='{rid}'] .badge.fail", timeout=5000)
    assert _rows(page) == 40
    assert page.eval_on_selector("#detail", "el => el.scrollTop") == top
    # "mehr laden" setzt nach dem Refresh korrekt fort (Cursor erhalten).
    page.click("#h-more")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 60")


def test_history_filter_survives_rerender(page):
    """Ein Detail-Re-Render (Auto-Refresh) lässt Filter-Eingabe und Liste der Historie unberührt."""
    _open_history(page)
    page.fill("#h-q", "uitest-appr")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 2")
    page.evaluate("refresh()")
    page.wait_for_timeout(300)
    assert page.input_value("#h-q") == "uitest-appr"
    assert _rows(page) == 2


def test_resume_updates_detail_while_loop_spec_open(page):
    """pause → resume aktualisiert Badge und Buttons sofort, auch bei offener Loop-Spec.

    Regression: Bei offener Loop-Spec übersprang refresh() den Detail-Render —
    nach "resume" blieb der Loop bis zum Browser-Reload als paused stehen.
    """
    _select_project(page)
    page.click("#loop-lint")
    page.wait_for_selector("#loopspec-lint .loopspec-step", timeout=5000)
    page.once("dialog", lambda dlg: dlg.accept(""))  # until-Prompt: leer = unbegrenzt
    page.click("#loop-lint button:has-text('pausieren')")
    page.wait_for_selector("#loop-lint .statebadge.paused")
    page.click("#loop-lint button:has-text('fortsetzen')")
    page.wait_for_function("document.querySelector('#loop-lint .statebadge') === null", timeout=30000)
    page.wait_for_selector("#loop-lint button:has-text('pausieren')", timeout=30000)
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
    """Run-Ids mit Anführungszeichen bleiben im data-*-Attribut (esc maskiert Quotes)."""
    rid = 'x" data-pwned="1'
    rec = {**RUN_RECORD, "id": rid, "started": "2026-01-03T00:00:00Z"}
    put_run("uitest", rec)
    _open_history(page)
    assert page.locator("#h-list [data-pwned]").count() == 0
    assert page.locator("#h-list .histrow").first.get_attribute("data-run") == rid


def test_left_column_is_accordion_with_many_loops(page):
    """Nur das gewählte Projekt zeigt Loops; inaktive bleiben sichtbar, der
    Zustand überlebt Re-Renders, und es gibt keinen verschachtelten Scroll."""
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
    # Inaktive Projekte per Scrollen der linken Spalte erreichbar und klickbar.
    page.locator("#projects .project").nth(2).scroll_into_view_if_needed()
    assert page.locator("#projects .project").nth(2).is_visible()
    for _ in range(3):
        page.evaluate("renderProjects()")
    assert page.locator("#projects .ploop").count() == 12
    # Kein verschachtelter Scrollbereich.
    assert page.eval_on_selector("#projects .ploops", "el => getComputedStyle(el).overflowY") == "visible"
    page.locator("#projects .project").nth(0).click()
    assert page.locator("#projects .ploop").count() == 2


def _write_failed_run(home, run_id, kind, started, steps=()):
    rec = {"id": run_id, "project": "uitest", "loop": "lint", "status": "fail", "trigger": "manual"}
    rec.update(started=started, finished=started, steps=list(steps))
    if kind:
        rec["failure_kind"] = kind
    put_run("uitest", rec)


def test_history_shows_and_filters_failure_kind(page, fabrikant_home):
    """Fehlerklasse (ADR 0035): Badge in Historie und Run-Modal, Filter nach Klasse; Altbestand = unknown."""
    step = {"name": "scan", "type": "shell", "status": "fail", "summary": "exit 127", "failure_kind": "environment"}
    _write_failed_run(fabrikant_home, "20260102T000000Z-uitest-env", "environment", "2026-01-02T00:00:00Z", [step])
    _write_failed_run(fabrikant_home, "20260103T000000Z-uitest-flaky", "transient", "2026-01-03T00:00:00Z")
    _write_failed_run(fabrikant_home, "20260104T000000Z-uitest-legacy", None, "2026-01-04T00:00:00Z")
    _open_history(page)
    page.wait_for_selector("#h-list .histrow[data-run='20260102T000000Z-uitest-env'] .badge.kind.environment")
    assert page.inner_text("#h-list .histrow[data-run='20260104T000000Z-uitest-legacy'] .badge.kind") == "unbekannt"
    assert page.locator(f"#h-list .histrow[data-run='{RUN_ID}'] .badge.kind").count() == 0  # pass: kein Badge
    page.select_option("#h-kind", "transient")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length === 1")
    assert "uitest-flaky" in page.inner_text("#h-list")
    page.select_option("#h-kind", "")
    page.wait_for_function("document.querySelectorAll('#h-list .histrow').length > 1")
    _open_run(page, "20260102T000000Z-uitest-env")
    page.wait_for_selector("#runlog .runmeta .badge.kind.environment")
    assert page.locator("#runlog .runstep .badge.kind.environment").count() == 1


# ---- XSS-Regression (Issue #268): keine Inline-Handler, Namen in data-* ----

# Kein `name:`-Feld → Projektname = Dateiname-Stamm (spec_sources.default_name),
# damit die Sonderzeichen im Namen aus dem Dateinamen kommen.
_XSS_SPEC = """\
description: "XSS-Regression-Test"
root: __ROOT__
repo:
  branch: main
loops:
  lint:
    description: "Lint-Loop"
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: "check", cmd: "echo lint"}
"""


@pytest.fixture
def xss_home(tmp_path, monkeypatch):
    """Isolierte FABRIKANT_HOME mit zwei Projekten, deren Namen Anführungszeichen
    und < > enthalten (Projektname = Dateiname-Stamm, ADR 0047)."""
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
    """Chromium-Seite auf der UI mit den XSS-Testprojekten."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 560})
        pg.goto(live_server())
        pg.wait_for_selector("#projects .project")
        yield pg
        browser.close()


def _find_project(page, name):
    """Projekt-Element per dataset.name finden (CSS-Selektor würde an den
    Anführungszeichen im Namen scheitern)."""
    return page.evaluate(
        """(n) => {
            const el = [...document.querySelectorAll('#projects .project')]
                .find((e) => e.dataset.name === n);
            return el ? { name: el.dataset.name, text: el.querySelector('.pname').textContent } : null;
        }""",
        name,
    )


def test_xss_quoted_names_render_clickable_no_exec(xss_page):
    """Namen mit ' " < werden gerendert, sind klickbar und führen keinen Code aus.

    Regressions-Schutz für Issue #268: wären die Werte in Inline-Handler
    (onclick="selectProject('…')") eingebettet, wäre XSS_BREAKOUT ein
    Injection-Vektor. Über data-* + Delegation bleiben sie harmlos."""
    page = xss_page
    # Beide Projekte sind in der Liste.
    assert page.locator("#projects .project").count() == 2
    # dataset.name liefert den Rohwert — die Werte sind Daten, kein Code.
    proj = _find_project(page, XSS_PROJECT)
    assert proj is not None
    assert proj["name"] == XSS_PROJECT
    # Der Name wird als Text gerendert (das < erzeugt kein Element).
    assert proj["text"].startswith(XSS_PROJECT)
    # Der Breakout-Name ist ebenfalls nur Daten (kein Code).
    assert _find_project(page, XSS_BREAKOUT)["name"] == XSS_BREAKOUT
    # Klick wählt das Projekt aus → Detail-View zeigt die Loop.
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
    # Kein Code wurde ausgeführt (wäre bei Inline-Handler + Breakout-Name der Fall).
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
    list labels it, offers no decision, and the run modal says who approved it and what it waits for."""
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
    assert page.locator("#runactions a, #runactions button").count() == 0
