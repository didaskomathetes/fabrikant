"""Browser test: step bar in the log tab (RunLogView) segments the real engine log.

The test drives a real 2-step run, feeds its log file (the engine's marker
format is thus part of the contract) line by line into the view and checks the active step,
end states and the click filter.
"""

from __future__ import annotations

import pytest

from fabrikant import config, engine
from fabrikant.messages import de, en

pytestmark = pytest.mark.browser

SPEC_YAML = """\
name: uitest
root: __ROOT__
loops:
  two:
    triggers:
      - {type: manual}
    steps:
      - {type: shell, name: "first step", cmd: "echo hello-one"}
      - {type: shell, name: "second", cmd: "echo hello-two && exit 1"}
"""


@pytest.fixture
def fabrikant_home(tmp_path, monkeypatch):
    home = tmp_path / "fabrikant_home"
    for d in ("projects", "runs", "state"):
        (home / d).mkdir(parents=True)
    (home / "projects" / "uitest.fabrikant.yaml").write_text(SPEC_YAML.replace("__ROOT__", str(home)))
    monkeypatch.setattr(config, "PROJECTS_DIR", home / "projects")
    monkeypatch.setattr(config, "RUNS_DIR", home / "runs")
    monkeypatch.setattr(config, "STATE_DIR", home / "state")
    return home


@pytest.fixture
def page(fabrikant_home, live_server):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page()
        pg.add_init_script("Object.defineProperty(navigator, 'language', {value: 'en-US'});")
        pg.goto(live_server())
        pg.wait_for_selector("#projects .project")
        yield pg
        browser.close()


def _log_text(fabrikant_home) -> str:
    engine.run_loop("uitest", "two", "manual")
    (log,) = (fabrikant_home / "runs" / "uitest").glob("*.log")
    return log.read_text(encoding="utf-8")


def test_step_bar_tracks_running_step_and_filters(page, fabrikant_home):
    lines = _log_text(fabrikant_home).splitlines(keepends=True)
    start2 = next(i for i, ln in enumerate(lines) if "▶ second" in ln)
    page.evaluate("() => openRunPanel('uitest / two', 'running')")
    page.evaluate("() => { window.v = new RunLogView(document.querySelector('#runlog')); }")

    # Midway through the second step: first done, second active.
    page.evaluate("(t) => v.append(t)", "".join(lines[: start2 + 1]))
    states = page.evaluate("() => v.segs.filter(s => !s.prelude).map(s => [s.name, s.state])")
    assert states == [["first step", "pass"], ["second", "running"]]
    assert page.locator(".logchip.running").inner_text().strip().endswith("second")

    # Rest including failure + run end.
    page.evaluate("(t) => v.append(t)", "".join(lines[start2 + 1 :]))
    states = page.evaluate("() => v.segs.filter(s => !s.prelude).map(s => [s.name, s.state])")
    assert states == [["first step", "pass"], ["second", "fail"]]
    assert page.locator(".logchip.running").count() == 0

    # Click on the first step shows only its log.
    page.locator(".logchip", has_text="first step").click()
    assert page.locator(".logseg:visible", has_text="hello-one").count() == 1
    assert page.locator(".logseg:visible", has_text="hello-two").count() == 0
    page.locator(".logchip", has_text="all").click()
    assert page.locator(".logseg:visible", has_text="hello-two").count() == 1


def test_step_bar_shows_planned_chain_pending_repeated_and_running(page):
    """#259: with the run's planned chain the step bar shows future steps as pending, collapses repeated
    steps into one chip with their round, pulses the running chip and filters all of a group's segments."""
    page.evaluate("() => openRunPanel('uitest / two', 'running')")
    page.evaluate(
        """() => {
            runPanelRec = {
                id: 'r-chain', project: 'uitest', loop: 'two', status: 'running',
                chain: [
                    {name: 'first step', type: 'shell', repeat: false},
                    {name: 'review', type: 'pr_review', repeat: true},
                    {name: 'gate', type: 'shell', repeat: true},
                    {name: 'later', type: 'shell', repeat: false},
                ],
                steps: [
                    {name: 'first step', type: 'shell', status: 'pass'},
                    {name: 'review', type: 'pr_review', status: 'pass', extra_records: [
                        {name: 'review · fix 1', type: 'agent', status: 'pass'},
                        {name: 'review · round 2', type: 'agent', status: 'pass'},
                    ]},
                ],
            };
            window.v = new RunLogView(document.querySelector('#runlog'));
        }"""
    )
    page.evaluate(
        "(t) => v.append(t)",
        "[00:00:00] run start\n"
        "[00:00:01] ▶ first step [shell]\n"
        "[00:00:02] ✔ first step (1s) ok\n"
        "[00:00:03] ▶ review [pr_review]\n"
        "[00:00:04] ✔ review (1s) ok\n"
        "[00:00:05] ▶ review · fix 1 [agent]\n"
        "[00:00:06] ✔ review · fix 1 (1s) fixed\n"
        "[00:00:07] ▶ review · round 2 [agent]\n"
        "[00:00:08] ✔ review · round 2 (1s) ok\n"
        "[00:00:09] ▶ gate [shell]\n",
    )
    # Raw log segments (names/states) are unchanged by the chain-aware rendering.
    segs = page.evaluate("() => v.segs.filter((s) => !s.prelude).map((s) => [s.name, s.state])")
    assert segs == [
        ["first step", "pass"],
        ["review", "pass"],
        ["review · fix 1", "pass"],
        ["review · round 2", "pass"],
        ["gate", "running"],
    ]
    chips = page.evaluate(
        """() => [...document.querySelectorAll('.logchip:not([data-seg="all"])')].map((el) => ({
            name: [...el.childNodes]
                .filter((n) => n.nodeType === Node.TEXT_NODE)
                .map((n) => n.textContent)
                .join('')
                .trim(),
            cls: el.className,
            seg: el.dataset.seg || '',
            segs: el.dataset.segs || '',
            tag: el.tagName,
            round: el.querySelector('.chainround')?.textContent || '',
            icon: el.querySelector('.rsicon').textContent,
        })).filter((c) => c.icon !== '')"""
    )
    by_name = {c["name"]: c for c in chips}
    assert [c["name"] for c in chips] == ["first step", "review", "gate", "later"]
    assert "pass" in by_name["first step"]["cls"].split()
    assert by_name["first step"]["seg"] == "1"
    assert "pass" in by_name["review"]["cls"].split()
    assert by_name["review"]["segs"] == "2,3,4"
    assert by_name["review"]["round"] == "round 2"
    assert "running" in by_name["gate"]["cls"].split()
    assert by_name["gate"]["seg"] == "5"
    assert by_name["gate"]["round"] == "round 1"
    assert page.eval_on_selector(".logchip.running", "el => getComputedStyle(el).animationName") != "none"
    assert "pending" in by_name["later"]["cls"].split()
    assert by_name["later"]["icon"] == "○"
    assert by_name["later"]["tag"] == "SPAN" and by_name["later"]["seg"] == "" and by_name["later"]["segs"] == ""
    assert "review · fix 1" not in by_name
    assert "review · round 2" not in by_name

    # A collapsed repeated-step chip filters all of its segments; "all" resets.
    page.locator(".logchip", has_text="review").click()
    assert page.evaluate("() => v.filter") == [2, 3, 4]
    assert page.locator(".logseg:visible").count() == 3
    assert "active" in page.locator(".logchip", has_text="review").get_attribute("class")
    page.locator(".logchip.pending").click()
    assert page.evaluate("() => v.filter") == [2, 3, 4]
    page.locator(".logchip", has_text="all").click()
    assert page.evaluate("() => v.filter") is None
    assert page.locator(".logseg:visible").count() == 6


def test_step_bar_check_does_not_advance_review_round(page):
    """A fix check is grouped with its repeated step but is not a review round."""
    page.evaluate("() => openRunPanel('uitest / two', 'running')")
    page.evaluate(
        """() => {
            runPanelRec = {
                id: 'r-check', project: 'uitest', loop: 'two', status: 'running',
                chain: [{name: 'review', type: 'pr_review', repeat: true}],
                steps: [{
                    name: 'review', type: 'pr_review', status: 'pass',
                    extra_records: [
                        {name: 'review · fix 1', type: 'agent', status: 'pass'},
                        {name: 'review · check 1', type: 'shell', status: 'pass'},
                        {name: 'review · round 2', type: 'agent', status: 'pass'},
                    ],
                }],
            };
            window.v = new RunLogView(document.querySelector('#runlog'));
        }"""
    )
    page.evaluate(
        "(t) => v.append(t)",
        "[00:00:00] ▶ review [pr_review]\n"
        "[00:00:01] ✔ review (1s) ok\n"
        "[00:00:02] ▶ review · round 2 [agent]\n"
        "[00:00:03] ✔ review · round 2 (1s) ok\n"
        "[00:00:04] ▶ review · fix 2 [agent]\n"
        "[00:00:05] ✔ review · fix 2 (1s) fixed\n"
        "[00:00:06] ▶ review · check 1 [shell]\n"
        "[00:00:07] ✔ review · check 1 (1s) ok\n",
    )
    chips = page.evaluate(
        """() => [...document.querySelectorAll('.logchip:not([data-seg="all"])')].map((el) => ({
            name: [...el.childNodes]
                .filter((n) => n.nodeType === Node.TEXT_NODE)
                .map((n) => n.textContent)
                .join('')
                .trim(),
            segs: el.dataset.segs || '',
            round: el.querySelector('.chainround')?.textContent || '',
        }))"""
    )
    assert len(chips) == 1
    assert chips[0]["name"] == "review"
    assert chips[0]["segs"] == "1,2,3,4"
    assert chips[0]["round"] == "round 2"
    # A check suffix never advances the planned chain round, even above the review round count.
    assert page.evaluate("() => splitChainExtraName('review · check 3')") == {
        "base": "review",
        "kind": "check",
        "n": 0,
    }
    resolved = page.evaluate(
        """() => {
            const [entry] = resolveRunChain({
                chain: [{name: 'review', type: 'pr_review', repeat: true}],
                steps: [{
                    name: 'review', type: 'pr_review', status: 'pass',
                    extra_records: [{name: 'review · check 3', type: 'shell', status: 'pass'}],
                }],
            });
            return {round: entry.round, state: entry.state};
        }"""
    )
    assert resolved == {"round": 1, "state": "pass"}


def test_step_bar_failed_review_stays_failed_after_passing_extras(page):
    """The base review's failure decides the chip when its extending segments come first in the log."""
    page.evaluate("() => openRunPanel('uitest / two', 'running')")
    page.evaluate(
        """() => {
            runPanelRec = {
                id: 'r-fail', project: 'uitest', loop: 'two', status: 'fail',
                chain: [{name: 'review', type: 'pr_review', repeat: true}],
                steps: [{
                    name: 'review', type: 'pr_review', status: 'fail',
                    extra_records: [
                        {name: 'review · fix 1', type: 'agent', status: 'pass'},
                        {name: 'review · round 2', type: 'agent', status: 'pass'},
                    ],
                }],
            };
            window.v = new RunLogView(document.querySelector('#runlog'));
        }"""
    )
    page.evaluate(
        "(t) => v.append(t)",
        "[00:00:00] ▶ review [pr_review]\n"
        "[00:00:01] ▶ review · fix 1 [agent]\n"
        "[00:00:02] ✔ review · fix 1 (1s) fixed\n"
        "[00:00:03] ▶ review · round 2 [agent]\n"
        "[00:00:04] ✔ review · round 2 (1s) ok\n"
        "[00:00:05] ✖ review failed (exit ?) — changes_requested\n",
    )
    segs = page.evaluate("() => v.segs.filter((s) => !s.prelude).map((s) => [s.name, s.state])")
    assert segs == [
        ["review", "fail"],
        ["review · fix 1", "pass"],
        ["review · round 2", "pass"],
    ]
    assert "review failed" in page.evaluate("() => v.segs[1].pre.textContent")
    assert "review failed" not in page.evaluate("() => v.segs[3].pre.textContent")
    chip = page.evaluate(
        """() => {
            const el = document.querySelector('.logchip:not([data-seg="all"])');
            return {cls: el.className, round: el.querySelector('.chainround')?.textContent || ''};
        }"""
    )
    assert "fail" in chip["cls"].split()
    assert "pass" not in chip["cls"].split()
    assert chip["round"] == "round 2"


def test_step_bar_running_repeated_step_is_one_chip_with_current_round(page):
    page.evaluate("() => openRunPanel('uitest / two', 'running')")
    page.evaluate(
        """() => {
            runPanelRec = {
                id: 'r-running', project: 'uitest', loop: 'two', status: 'running',
                chain: [{name: 'review', type: 'pr_review', repeat: true}],
                steps: [{
                    name: 'review', type: 'pr_review', status: 'running',
                    extra_records: [
                        {name: 'review · fix 1', type: 'agent', status: 'pass'},
                        {name: 'review · round 2', type: 'agent', status: 'running'},
                    ],
                }],
            };
            window.v = new RunLogView(document.querySelector('#runlog'));
        }"""
    )
    page.evaluate(
        "(t) => v.append(t)",
        "[00:00:00] ▶ review [pr_review]\n"
        "[00:00:01] ▶ review · fix 1 [agent]\n"
        "[00:00:02] ✔ review · fix 1 (1s) fixed\n"
        "[00:00:03] ▶ review · round 2 [agent]\n",
    )
    chips = page.evaluate(
        """() => [...document.querySelectorAll('.logchip:not([data-seg="all"])')].map((el) => ({
            cls: el.className,
            segs: el.dataset.segs || '',
            round: el.querySelector('.chainround')?.textContent || '',
            icon: el.querySelector('.rsicon').textContent,
        }))"""
    )
    assert len(chips) == 1
    assert "running" in chips[0]["cls"].split()
    assert chips[0]["icon"] == "▶"
    assert chips[0]["segs"] == "1,2,3"
    assert chips[0]["round"] == "round 2"


def test_step_bar_shows_a_paused_step_as_waiting(page):
    """A step that waits for a person has no end marker in the log: its chip takes the state of the record."""
    page.evaluate(
        """() => {
            openRunPanel('uitest / two', 'needs_approval');
            runPanelRec = {
                id: 'r-wait', project: 'uitest', loop: 'two', status: 'needs_approval',
                chain: [{name: 'gate', type: 'human_gate', repeat: false}],
                steps: [{name: 'gate', type: 'human_gate', status: 'waiting'}],
            };
            window.v = new RunLogView(document.querySelector('#runlog'));
            v.append('[00:00:00] ▶ gate [human_gate]\\n');
        }"""
    )
    assert page.locator(".logchip.waiting", has_text="gate").count() == 1
    assert page.locator(".logchip.running").count() == 0


_RESUMED_STATES = """() => v.chipPlan().filter((c) => !c.prelude).map((c) => [c.name, c.state, c.segs.length])"""


@pytest.mark.parametrize("step_type", ["human_gate", "pr_review"])
@pytest.mark.parametrize("ended_run", [False, True])
def test_step_bar_joins_a_step_resumed_after_a_pause(page, step_type, ended_run):
    """A resumed step starts a second time in the log: one chip, with the result of the newest start."""
    page.evaluate(
        """([type, ended]) => {
            openRunPanel('uitest / two', 'running');
            runPanelRec = {
                id: 'r-resumed', project: 'uitest', loop: 'two', status: 'running',
                chain: [{name: 'gate', type, repeat: type === 'pr_review'}, {name: 'after', type: 'shell', repeat: false}],
                steps: [],
            };
            window.v = new RunLogView(document.querySelector('#runlog'));
            v.append(`[00:00:00] ▶ gate [${type}]\n`);
            if (ended) v.append('[00:00:01] ■ paused\\n');
            v.append(`[00:01:00] ▶ gate [${type}]\n`);
        }""",
        [step_type, ended_run],
    )
    assert page.evaluate(_RESUMED_STATES) == [["gate", "running", 2], ["after", "pending", 0]]
    page.evaluate("() => v.append('[00:01:01] ✔ gate (1s) ok\\n[00:01:01] ▶ after [shell]\\n')")
    assert page.evaluate(_RESUMED_STATES) == [["gate", "pass", 2], ["after", "running", 1]]
    page.evaluate("() => v.append('[00:01:02] ✔ after (1s) ok\\n[00:01:02] ■ PASS\\n')")
    assert page.evaluate(_RESUMED_STATES) == [["gate", "pass", 2], ["after", "pass", 1]]


def test_step_bar_keeps_two_finished_steps_of_the_same_name_apart(page):
    page.evaluate(
        """() => {
            openRunPanel('uitest / two', 'running');
            const step = {name: 'same', type: 'shell', repeat: false};
            runPanelRec = {
                id: 'r-same', project: 'uitest', loop: 'two', status: 'running', chain: [step, step], steps: [],
            };
            window.v = new RunLogView(document.querySelector('#runlog'));
            v.append('[00:00:00] ▶ same [shell]\\n[00:00:01] ✔ same (1s) ok\\n[00:00:01] ▶ same [shell]\\n');
        }"""
    )
    assert page.evaluate(_RESUMED_STATES) == [["same", "pass", 1], ["same", "running", 1]]


@pytest.mark.parametrize("messages", [de.MESSAGES, en.MESSAGES], ids=["de", "en"])
@pytest.mark.parametrize(
    ("key", "state"),
    [
        ("engine.step_timeout", "fail"),
        ("engine.step_idle_timeout", "fail"),
        ("engine.step_idle_timeout_tests", "fail"),
        ("engine.error", "fail"),
        ("engine.extra_aborted", "fail"),
        ("engine.step_canceled", "canceled"),
    ],
)
def test_step_bar_reads_every_end_message_of_the_engine(page, messages, key, state):
    """The step bar takes results from translated log lines: a new wording must still close the step."""
    line = messages[key].format(sname="b", name="b", timeout=5, stale_after=5, tests="t", e="boom")
    page.evaluate(
        """(line) => {
            openRunPanel('uitest / two', 'running');
            window.v = new RunLogView(document.querySelector('#runlog'));
            v.append(`[00:00:00] ▶ b [shell]\n[00:00:05] ${line}\n[00:00:05] ▶ after [shell]\n`);
        }""",
        line,
    )
    assert page.evaluate("() => v.segs.slice(1).map((s) => [s.name, s.state])") == [["b", state], ["after", "running"]]


def test_a_canceled_step_looks_the_same_in_both_views(page):
    page.evaluate(
        """() => {
            openRunPanel('uitest / two', 'canceled');
            const step = {name: 'b', type: 'shell'};
            runPanelRec = {
                id: 'r-cancel', project: 'uitest', loop: 'two', status: 'canceled', trigger: 'manual',
                chain: [{...step, repeat: false}], steps: [{...step, status: 'canceled'}],
            };
            showRunTab('overview');
        }"""
    )
    icons = page.locator("#runlog .rsicon").all_inner_texts()
    assert icons == ["⊘", "⊘"]  # the chain and the step list
    page.evaluate(
        """() => {
            window.v = new RunLogView(document.querySelector('#runlog'));
            v.append('[00:00:00] ▶ b [shell]\\n[00:00:05] ⊘ b cancelled\\n[00:00:05] ■ CANCELED\\n');
        }"""
    )
    assert page.locator(".logchip.canceled .rsicon").all_inner_texts() == ["⊘"]


@pytest.mark.parametrize("extra", [("gate · fix 1", "agent"), ("gate · retry 1", "shell")], ids=["fix", "retry"])
def test_a_gate_canceled_in_a_fix_round_is_canceled_in_both_views(page, extra):
    name, step_type = extra
    states = page.evaluate(
        """([name, type]) => {
            openRunPanel('uitest / two', 'canceled');
            const gate = {name: 'gate', type: 'shell'};
            runPanelRec = {
                id: 'r-cancel-fix', project: 'uitest', loop: 'two', status: 'canceled', trigger: 'manual',
                chain: [{...gate, repeat: true}],
                steps: [{...gate, status: 'canceled', extra_records: [{name, type, status: 'error'}]}],
            };
            window.v = new RunLogView(document.querySelector('#runlog'));
            v.append('[00:00:00] ▶ gate [shell]\\n[00:00:01] ✖ gate failed (exit 1)\\n');
            v.append(`[00:00:01] ▶ ${name} [${type}]\\n[00:00:02] ✖ ${name} aborted\\n[00:00:02] ⊘ gate cancelled\\n`);
            return [resolveRunChain(runPanelRec)[0].state, v.chipPlan().filter((c) => !c.prelude).map((c) => c.state)];
        }""",
        [name, step_type],
    )
    assert states == ["canceled", ["canceled"]]
