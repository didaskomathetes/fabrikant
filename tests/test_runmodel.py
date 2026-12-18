"""runmodel: transition tables (all allowed and all forbidden transitions), error type, run properties."""

import itertools

import pytest

from fabrikant.runmodel import (
    APPROVAL_TRANSITIONS,
    RUN_TRANSITIONS,
    STEP_TRANSITIONS,
    ApprovalStatus,
    InvalidTransition,
    Run,
    RunStatus,
    StepStatus,
    check_transition,
)

MACHINES = [
    (RunStatus, RUN_TRANSITIONS),
    (StepStatus, STEP_TRANSITIONS),
    (ApprovalStatus, APPROVAL_TRANSITIONS),
]

# Expected transitions, spelled out independently of the tables (ADR 0034 no. 2).
EXPECTED_RUN = {
    "queued": {"running", "error", "canceled"},
    "running": {
        "needs_approval",
        "pass",
        "fail",
        "error",
        "rejected",
        "canceled",
    },  # rejected: a resumed run's gate (ADR 0078)
    "needs_approval": {"running", "rejected", "error", "canceled"},
    "pass": set(),
    "fail": set(),
    "error": set(),
    "rejected": set(),
    "canceled": set(),
}
EXPECTED_STEP = {
    "running": {"waiting", "pass", "fail", "timeout", "error", "canceled"},
    "waiting": {"running"},
    "pass": set(),
    "fail": set(),
    "timeout": set(),
    "error": set(),
    "skipped": set(),
    "canceled": set(),
}
EXPECTED_APPROVAL = {
    "pending": {"queued", "approved", "rejected"},
    "queued": {"approved", "rejected", "pending"},
    "approved": set(),
    "rejected": set(),
}


@pytest.mark.parametrize(("enum_cls", "table"), MACHINES)
def test_table_covers_every_status(enum_cls, table):
    assert set(table) == set(enum_cls)


@pytest.mark.parametrize(
    ("enum_cls", "table", "expected"),
    [
        (RunStatus, RUN_TRANSITIONS, EXPECTED_RUN),
        (StepStatus, STEP_TRANSITIONS, EXPECTED_STEP),
        (ApprovalStatus, APPROVAL_TRANSITIONS, EXPECTED_APPROVAL),
    ],
)
def test_all_pairs_allowed_or_forbidden(enum_cls, table, expected):
    for current, target in itertools.product(enum_cls, repeat=2):
        if target.value in expected[current.value]:
            assert check_transition(table, current, target) is target
        else:
            with pytest.raises(InvalidTransition):
                check_transition(table, current, target)


def test_invalid_transition_message_names_states():
    with pytest.raises(InvalidTransition, match=r"pass → running"):
        check_transition(RUN_TRANSITIONS, RunStatus.PASS, RunStatus.RUNNING)


def test_invalid_transition_is_value_error():
    assert issubclass(InvalidTransition, ValueError)


def test_queued_and_tier_approval_are_real_states():
    assert RunStatus.QUEUED in RUN_TRANSITIONS
    assert ApprovalStatus.QUEUED in APPROVAL_TRANSITIONS


def test_run_properties():
    run = Run(id="1", project="p", loop="l", status=RunStatus.NEEDS_APPROVAL, waiting_step="tier-approval")
    assert run.awaiting_tier_approval and not run.is_terminal
    gate = Run(id="1", project="p", loop="l", status=RunStatus.NEEDS_APPROVAL, waiting_step="deploy")
    assert not gate.awaiting_tier_approval
    done = Run(id="1", project="p", loop="l", status=RunStatus.PASS, waiting_step="tier-approval")
    assert done.is_terminal and not done.awaiting_tier_approval


# ---------------------------------------------------------------- Verdict (business step result)
def test_verdict_line_round_trips_and_rejects_invalid_words():
    from fabrikant.runmodel import split_verdict, verdict_line

    assert split_verdict(f"a\n{verdict_line('fail')}\nrelay done\n") == ("a\nrelay done\n", "fail")
    assert split_verdict(f"{verdict_line('pass')}\n{verdict_line('blocked')}")[1] == "blocked"  # last one wins
    assert split_verdict("::fabrikant-verdict::BAD\nx") == ("x", "")  # invalid: removed, but no verdict
    assert split_verdict("say ::fabrikant-verdict::fail inline") == ("say ::fabrikant-verdict::fail inline", "")
    for bad in ("", "Fail", "x" * 21, "a b"):
        with pytest.raises(ValueError):
            verdict_line(bad)


def test_run_verdict_is_the_last_reported_step_verdict():
    from fabrikant.runmodel import Run, RunStatus, Step, StepStatus

    steps = (
        Step("a", "shell", StepStatus.PASS, verdict="pass"),
        Step("b", "shell", StepStatus.PASS, verdict="fail"),
        Step("c", "shell", StepStatus.PASS),
    )
    assert Run(id="r", project="p", loop="l", status=RunStatus.PASS, steps=steps).verdict == "fail"
    assert Run(id="r", project="p", loop="l", status=RunStatus.PASS).verdict == ""


# ---------------------------------------------------------------- warnings / done
def test_split_warnings_strips_lines_and_skips_empty():
    from fabrikant.runmodel import WARNING_MARKER, split_warnings

    text = f"a\n{WARNING_MARKER} x  \n{WARNING_MARKER}\nsay {WARNING_MARKER}y\n{WARNING_MARKER}z"
    assert split_warnings(text) == (f"a\nsay {WARNING_MARKER}y\n", ["x", "z"])


def test_split_done_only_whole_lines():
    from fabrikant.runmodel import DONE_MARKER, split_done

    assert split_done(f"a\n{DONE_MARKER}  \nb\n") == ("a\nb\n", True)
    assert split_done(f"say {DONE_MARKER}\n") == (f"say {DONE_MARKER}\n", False)  # inline: not a marker
    assert split_done("x") == ("x", False)


# ---------------------------------------------------------------- created issues (gate sign-off)
def test_split_issues_strips_lines_and_normalizes_refs():
    from fabrikant.runmodel import ISSUE_MARKER, split_issues

    text = (
        f"created: a\n{ISSUE_MARKER}https://gh/o/r/issues/506\n{ISSUE_MARKER}#7\n"
        f"{ISSUE_MARKER}not-a-ref\nsay {ISSUE_MARKER}#8\n{ISSUE_MARKER}\n{ISSUE_MARKER} https://gl/o/r/-/issues/9 "
    )
    rest, refs = split_issues(text)
    # whole lines only; URLs/`owner/repo#N` keep their repository, bare `#N` stays bare; junk dropped
    assert refs == ["o/r#506", "#7", "o/r#9"]
    assert rest == "created: a\nsay ::fabrikant-issue::#8\n"  # inline marker stays; empty line stripped


def test_issue_ref_keeps_repo_allows_query_and_takes_first_ref():
    from fabrikant.runmodel import issue_ref

    assert issue_ref("https://gh/o/r/issues/506?foo=1") == "o/r#506"  # query suffix tolerated
    assert issue_ref("https://gh/o/r/issues/506 created") == "o/r#506"  # prose after the URL is ignored too
    assert issue_ref("o/r#12") == "o/r#12"  # explicit repository form, distinct from bare `#12`
    assert issue_ref("#12") == "#12"
    assert issue_ref("created `#5` and `#6`") == "#5"  # one marker line = one issue (first reference)
    assert issue_ref("no ref") == ""


def test_issue_ref_keeps_a_gitlab_nested_group():
    from fabrikant.runmodel import issue_ref

    # The whole namespace survives, so same-named projects in different groups stay distinct.
    assert issue_ref("https://gitlab.example/group/sub/project/-/issues/9") == "group/sub/project#9"
    assert issue_ref("https://gitlab.example/group/sub/project/-/issues/9 created") == "group/sub/project#9"
    assert issue_ref("group/sub/project/-/issues/9") == "group/sub/project#9"
    assert issue_ref("group/sub/project#9") == "group/sub/project#9"
    assert issue_ref("https://gh/my-org/my-repo/issues/506") == "my-org/my-repo#506"


def test_register_created_issues_appends_and_dedupes_refs():
    from fabrikant.runmodel import CREATED_ISSUES_VAR, MAX_CREATED_ISSUES, register_created_issues

    ctx: dict = {}
    register_created_issues(ctx, ["#1", "#2", "#1", ""])
    assert ctx[CREATED_ISSUES_VAR] == "#1\n#2"
    register_created_issues(ctx, [f"#{i}" for i in range(MAX_CREATED_ISSUES + 5)])
    lines = ctx[CREATED_ISSUES_VAR].splitlines()
    # First-seen order, uncapped in the variable: the tier gate caps its list and marks the overflow.
    assert lines[:2] == ["#1", "#2"] and len(lines) == MAX_CREATED_ISSUES + 5
    register_created_issues(ctx, [])
    assert ctx[CREATED_ISSUES_VAR].splitlines() == lines  # nothing to add: the variable stays


def test_register_created_issues_dedupes_bare_and_repo_forms_of_one_issue():
    from fabrikant.runmodel import CREATED_ISSUES_VAR, register_created_issues

    ctx: dict = {}
    register_created_issues(ctx, ["o/r#506"])
    register_created_issues(ctx, ["#506"])  # same issue, bare form from a shell marker: not listed twice
    assert ctx[CREATED_ISSUES_VAR] == "o/r#506"
    register_created_issues(ctx, ["#507"])
    register_created_issues(ctx, ["o/r#507"])  # upgrades the bare entry in place, keeps its position
    assert ctx[CREATED_ISSUES_VAR] == "o/r#506\no/r#507"
    register_created_issues(ctx, ["other/repo#506"])  # same number, different repository: distinct
    assert ctx[CREATED_ISSUES_VAR] == "o/r#506\no/r#507\nother/repo#506"
