"""run_meta: issue/PR links from variables, approval context and trigger."""

from fabrikant.runmeta import run_meta

SPEC = {"github": "o/r"}


def test_issue_trigger_with_vars_and_pr_url():
    rec = {
        "trigger": "on_issue:#290",
        "vars": {
            "issue_number": "290",
            "issue_title": "T",
            "pr_url": "https://github.com/o/r/pull/7",
            "pr_number": "7",
        },
    }
    meta = run_meta(SPEC, rec)
    assert meta["issue"] == {"number": "290", "title": "T", "url": "https://github.com/o/r/issues/290"}
    assert meta["pr"]["url"] == "https://github.com/o/r/pull/7"
    assert meta["pr"]["number"] == "7"


def test_pr_trigger_only():
    meta = run_meta(SPEC, {"trigger": "on_pr:#5@abc"})
    assert meta == {"pr": {"number": "5", "title": "", "url": "https://github.com/o/r/pull/5", "author": ""}}


def test_pr_from_approval_without_repo():
    rec = {"trigger": "manual", "approval": {"pr": "https://x/pull/9", "pr_title": "Fix"}}
    assert run_meta(None, rec) == {"pr": {"number": "9", "title": "Fix", "url": "https://x/pull/9", "author": ""}}


def test_pr_author_from_vars():
    rec = {
        "trigger": "on_pr:#7@abc",
        "vars": {"pr_number": "7", "pr_title": "Fix", "pr_url": "https://github.com/o/r/pull/7", "pr_author": "alice"},
    }
    meta = run_meta(SPEC, rec)
    assert meta["pr"] == {
        "number": "7",
        "title": "Fix",
        "url": "https://github.com/o/r/pull/7",
        "author": "alice",
    }


def test_queued_pr_meta_uses_queued_trigger_vars():
    rec = {
        "trigger": "on_pr:#7@abc",
        "status": "queued",
        "queued_vars": {
            "pr_number": "7",
            "pr_title": "Fix",
            "pr_url": "https://github.com/o/r/pull/7",
            "pr_author": "alice",
        },
    }
    assert run_meta(SPEC, rec)["pr"] == {
        "number": "7",
        "title": "Fix",
        "url": "https://github.com/o/r/pull/7",
        "author": "alice",
    }


def test_queued_issue_meta_uses_queued_trigger_vars():
    rec = {
        "trigger": "on_issue:#12",
        "status": "queued",
        "queued_vars": {"issue_number": "12", "issue_title": "Broken"},
    }
    assert run_meta(SPEC, rec)["issue"] == {
        "number": "12",
        "title": "Broken",
        "url": "https://github.com/o/r/issues/12",
    }


def test_started_vars_take_precedence_over_queued_vars():
    rec = {
        "trigger": "on_pr:#7",
        "vars": {"pr_number": "7", "pr_title": "Started"},
        "queued_vars": {"pr_number": "7", "pr_title": "Queued", "pr_author": "old"},
    }
    assert run_meta(SPEC, rec)["pr"] == {
        "number": "7",
        "title": "Started",
        "url": "https://github.com/o/r/pull/7",
        "author": "",
    }


def test_nothing():
    assert run_meta(SPEC, {"trigger": "manual"}) == {}
