"""fabrikant/scripts/wait-ci.py: required check-runs are classified by their conclusion, even when
GitHub leaves status stuck at in_progress (issue #787)."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest
from helpers import load_script

from fabrikant import config

SCRIPT = config.SCRIPTS_DIR / "wait-ci.py"
SHIM = Path(__file__).resolve().parent.parent / "scripts" / "wait-ci.py"
REPO = "o/r"
PR = 782
HEAD = "a" * 40


@pytest.fixture(scope="module")
def mod():
    # Module name inside the package so that `--cov=fabrikant` (CI gate) measures the script.
    return load_script(SCRIPT.name, "fabrikant.scripts.wait_ci", SCRIPT.parent)


def _run(status: str = "in_progress", conclusion: str | None = "success", name: str = "ci", **extra) -> dict:
    return {"name": name, "status": status, "conclusion": conclusion, **extra}


class FakeGh:
    """Maps `gh` command prefixes to scripted payloads and records every call."""

    def __init__(self, *, head: str = HEAD, base: str = "main", runs: list[dict] | None = None, pages=None):
        self.head = head
        self.base = base
        self.pages = (
            pages
            if pages is not None
            else [{"total_count": len(runs or []), "check_runs": runs if runs is not None else [_run()]}]
        )
        self.calls: list[tuple[str, ...]] = []
        self.page = 0

    def __call__(self, *args: str):
        self.calls.append(args)
        if args[:2] == ("pr", "view"):
            return {"headRefOid": self.head, "baseRefName": self.base}
        if args[0] == "api":
            payload = self.pages[min(self.page, len(self.pages) - 1)]
            self.page += 1
            return payload
        raise AssertionError(f"unexpected gh call: {args}")


# ── classification ──


@pytest.mark.parametrize(
    ("run", "state", "anomaly"),
    [
        (None, "missing", False),
        (_run("completed", "success"), "satisfied", False),
        (_run("completed", "neutral"), "satisfied", False),
        (_run("completed", "skipped"), "satisfied", False),
        (_run("in_progress", "success"), "satisfied", True),  # the stuck check-run shape (#787)
        (_run("in_progress", "neutral"), "satisfied", True),
        (_run("queued", "skipped"), "satisfied", True),
        (_run("IN_PROGRESS", "SUCCESS"), "satisfied", True),  # GraphQL-style case
        (_run("completed", "failure"), "failed", False),
        (_run("completed", "timed_out"), "failed", False),
        (_run("in_progress", "failure"), "failed", False),
        (_run("completed", "cancelled"), "failed", False),
        (_run("completed", None), "pending", False),
        (_run("in_progress", None), "pending", False),
        (_run("", None), "pending", False),
    ],
)
def test_classify_check(mod, run, state, anomaly):
    verdict = mod.classify_check("breaking-change", run)
    assert verdict.state == state
    assert verdict.anomaly is anomaly
    if run is None:
        assert verdict.detail == "no check-run"
    elif state == "satisfied" and not anomaly:
        assert verdict.detail == str(run["conclusion"]).lower()
    else:
        assert "status=" in verdict.detail


def test_latest_check_runs_keeps_the_newest_run_per_name(mod):
    old = _run("completed", "failure", name="ci", id=1, started_at="2026-01-01T00:00:00Z")
    new = _run("in_progress", "success", name="ci", id=2, started_at="2026-01-01T00:01:00Z")
    other = _run("completed", "success", name="lint", id="not-an-int", started_at="")
    unnamed = {"status": "completed", "conclusion": "success"}
    latest = mod.latest_check_runs([new, old, other, unnamed])
    assert latest == {"ci": new, "lint": other}


def test_evaluate_checks_preserves_required_order_and_marks_missing(mod):
    runs = [_run("in_progress", "success", name="a")]
    verdicts = mod.evaluate_checks(["a", "b"], runs)
    assert [(v.name, v.state.value) for v in verdicts] == [("a", "satisfied"), ("b", "missing")]


# ── API fetching ──


def test_resolve_head_uses_sha_when_given(mod):
    assert mod.resolve_head(REPO, PR, HEAD, gh=FakeGh()) == (HEAD, "")


def test_resolve_head_reads_the_pr(mod):
    gh = FakeGh(head=HEAD, base="release")
    assert mod.resolve_head(REPO, PR, gh=gh) == (HEAD, "release")
    assert gh.calls == [("pr", "view", str(PR), "--repo", REPO, "--json", "headRefOid,baseRefName")]


def test_resolve_head_rejects_bad_payloads(mod):
    with pytest.raises(mod.GhError, match="unexpected payload"):
        mod.resolve_head(REPO, PR, gh=lambda *a: ["not", "a", "dict"])
    with pytest.raises(mod.GhError, match="no head commit"):
        mod.resolve_head(REPO, PR, gh=lambda *a: {"headRefOid": ""})


def test_fetch_check_runs_filters_non_dicts_and_paginates(mod, monkeypatch):
    monkeypatch.setattr(mod, "PAGE_SIZE", 2)
    gh = FakeGh(
        pages=[
            {"total_count": 3, "check_runs": [_run(name="a"), "bad"]},
            {"total_count": 3, "check_runs": [_run(name="b")]},
        ]
    )
    runs = mod.fetch_check_runs(REPO, HEAD, gh=gh)
    assert [r["name"] for r in runs] == ["a", "b"]
    assert gh.calls[-1] == ("api", f"repos/{REPO}/commits/{HEAD}/check-runs?per_page=2&page=2")


def test_fetch_check_runs_stops_when_total_count_is_reached(mod, monkeypatch):
    monkeypatch.setattr(mod, "PAGE_SIZE", 1)
    gh = FakeGh(pages=[{"total_count": 1, "check_runs": [_run(name="a")]}])
    assert len(mod.fetch_check_runs(REPO, HEAD, gh=gh)) == 1
    assert gh.page == 1


def test_fetch_check_runs_rejects_a_bad_payload(mod):
    with pytest.raises(mod.GhError, match="no check_runs list"):
        mod.fetch_check_runs(REPO, HEAD, gh=lambda *a: {"total_count": 0})


# ── wait loop ──


def test_stuck_in_progress_success_passes_with_anomaly_note(mod):
    gh = FakeGh(runs=[_run("in_progress", "success", name="breaking-change")])
    out = io.StringIO()
    sleeps: list[float] = []
    rc = mod.wait_ci(
        REPO,
        PR,
        ["breaking-change"],
        gh=gh,
        clock=lambda: 0.0,
        sleep=sleeps.append,
        out=out,
    )
    text = out.getvalue()
    assert rc == 0
    assert sleeps == []
    assert "check-run 'breaking-change' reports status=in_progress conclusion=success" in text
    assert "treating it as satisfied" in text
    assert "all 1 required checks satisfied (breaking-change stuck in_progress" in text
    assert "base main" in text  # resolved from the PR when --base is not given


def test_normal_green_check_passes_without_anomaly_note(mod):
    gh = FakeGh(runs=[_run("completed", "success", name="ci")])
    out = io.StringIO()
    rc = mod.wait_ci(REPO, PR, ["ci"], base="release", sha=HEAD, gh=gh, clock=lambda: 0.0, out=out)
    assert rc == 0
    text = out.getvalue()
    assert "NOTE:" not in text
    assert "base release" in text and "all 1 required checks satisfied" in text
    assert "stuck in_progress" not in text


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_failing_conclusion_fails_the_wait(mod, conclusion):
    gh = FakeGh(runs=[_run("in_progress", conclusion, name="ci")])
    out = io.StringIO()
    rc = mod.wait_ci(REPO, PR, ["ci"], gh=gh, clock=lambda: 0.0, out=out)
    assert rc == 1
    assert f"check ci failed (status=in_progress conclusion={conclusion})" in out.getvalue()


def test_missing_check_waits_until_it_appears(mod):
    gh = FakeGh(
        pages=[
            {"total_count": 0, "check_runs": []},
            {"total_count": 1, "check_runs": [_run("in_progress", "success", name="ci")]},
        ]
    )
    out = io.StringIO()
    sleeps: list[float] = []
    rc = mod.wait_ci(REPO, PR, ["ci"], gh=gh, clock=lambda: 0.0, sleep=sleeps.append, out=out)
    text = out.getvalue()
    assert rc == 0
    assert sleeps == [mod.DEFAULT_INTERVAL_S]
    assert "waiting for ci (missing: no check-run)" in text
    assert text.count("NOTE:") == 1


def test_anomaly_note_is_printed_once_while_other_checks_wait(mod):
    pages = [
        {
            "total_count": 2,
            "check_runs": [_run("in_progress", "success", name="stuck"), _run("in_progress", None, name="slow")],
        },
        {
            "total_count": 2,
            "check_runs": [_run("in_progress", "success", name="stuck"), _run("completed", "success", name="slow")],
        },
    ]
    out = io.StringIO()
    rc = mod.wait_ci(
        REPO, PR, ["stuck", "slow", "stuck"], gh=FakeGh(pages=pages), clock=lambda: 0.0, sleep=lambda _: None, out=out
    )
    text = out.getvalue()
    assert rc == 0
    assert text.count("NOTE:") == 1
    assert "waiting for slow (pending: status=in_progress)" in text


def test_timeout_expiry_fails_with_the_budget_message(mod):
    gh = FakeGh(runs=[_run("in_progress", None, name="ci")])
    out = io.StringIO()
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    rc = mod.wait_ci(
        REPO,
        PR,
        ["ci"],
        timeout_s=100.0,
        interval_s=60.0,
        gh=gh,
        clock=lambda: now[0],
        sleep=sleep,
        out=out,
    )
    text = out.getvalue()
    assert rc == 1
    assert sleeps == [60.0, 40.0]  # the last sleep is capped by the remaining budget
    assert "waiting for ci (pending: status=in_progress); 100s left" in text
    assert "required checks not green after 1.66667 minutes" in text


def test_zero_timeout_still_polls_once_before_failing(mod):
    gh = FakeGh(runs=[])
    out = io.StringIO()
    rc = mod.wait_ci(REPO, PR, ["ci"], timeout_s=0.0, gh=gh, clock=lambda: 0.0, out=out)
    assert rc == 1
    assert gh.page == 1
    assert "required checks not green after 0 minutes" in out.getvalue()


# ── gh subprocess and CLI ──


def test_gh_json_parses_output_and_reports_errors(mod, monkeypatch):
    ok = subprocess.CompletedProcess(["gh"], 0, stdout='{"a": 1}', stderr="")
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: ok)
    assert mod.gh_json("api", "x") == {"a": 1}

    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(["gh"], 1, "", "boom"))
    with pytest.raises(mod.GhError, match="gh api failed \\(exit 1\\): boom"):
        mod.gh_json("api", "x")

    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(["gh"], 0, "not json", ""))
    with pytest.raises(mod.GhError, match="invalid JSON"):
        mod.gh_json("api", "x")

    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(["gh"], 0, "", ""))
    assert mod.gh_json() is None


def test_parse_args_flags_and_positional_forms(mod):
    args = mod._parse_args(["7", "--repo", REPO, "--base", "dev", "--checks", "lint,test", "--checks", "lint", "docs"])
    assert (args.repo, args.pr, args.base, args.checks, args.sha) == (REPO, 7, "dev", ("lint", "test", "docs"), None)

    args = mod._parse_args([REPO, "7", "main", "lint", "test"])
    assert (args.repo, args.pr, args.base, args.checks) == (REPO, 7, "main", ("lint", "test"))

    args = mod._parse_args([REPO, "7", "lint"])
    assert (args.base, args.checks) == ("", ("lint",))


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["7", "--checks", "ci"], "--repo OWNER/NAME is required"),
        ([REPO, "--checks", "ci"], "PR number is required"),
        ([REPO, "abc", "--checks", "ci"], "PR number must be an integer"),
        ([REPO, "0", "--checks", "ci"], "PR number must be positive"),
        ([REPO, "7"], "at least one required check is required"),
        ([REPO, "7", "--checks", "ci", "--timeout", "-1"], "--timeout must be >= 0"),
        ([REPO, "7", "--checks", "ci", "--interval", "-1"], "--interval must be >= 0"),
    ],
)
def test_parse_args_rejects_invalid_input(mod, argv, message, capsys):
    with pytest.raises(SystemExit) as exc:
        mod._parse_args(argv)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_main_passes_parsed_args_to_wait_ci(mod, monkeypatch):
    seen = {}

    def fake_wait(repo, pr, checks, **kwargs):
        seen.update(repo=repo, pr=pr, checks=checks, **kwargs)
        return 0

    monkeypatch.setattr(mod, "wait_ci", fake_wait)
    assert mod.main(["7", "--repo", REPO, "--checks", "ci", "--sha", HEAD, "--timeout", "5", "--interval", "1"]) == 0
    assert seen == {
        "repo": REPO,
        "pr": 7,
        "checks": ("ci",),
        "base": "",
        "sha": HEAD,
        "timeout_s": 5.0,
        "interval_s": 1.0,
    }


def test_main_reports_gh_errors_as_exit_one(mod, monkeypatch, capsys):
    def fail(*args):
        raise mod.GhError("network down")

    monkeypatch.setattr(mod, "gh_json", fail)
    assert mod.main(["7", "--repo", REPO, "--checks", "ci"]) == 1
    assert "wait-ci: ERROR: network down" in capsys.readouterr().err


def test_shim_help_runs_the_packaged_script():
    p = subprocess.run(["python3", str(SHIM), "--help"], capture_output=True, text=True, check=False)
    assert p.returncode == 0
    assert "wait-ci.py" in p.stdout


# ── conflict, missing checks, and re-trigger (issue #910) ──

NEW_HEAD = "b" * 40
OLD_DATE = "2000-01-01T00:00:00Z"


class RouteGh:
    """Routes `gh` calls by endpoint for conflict, commit, retrigger and check-run scenarios."""

    def __init__(
        self,
        *,
        pr: dict | None = None,
        check_runs: dict[str, list[dict]] | None = None,
        commits: dict[str, dict] | None = None,
        pull: dict | None = None,
        created: dict | None = None,
        new_head: str = NEW_HEAD,
    ):
        self.pr = pr if pr is not None else {"headRefOid": HEAD, "baseRefName": "main"}
        self.check_runs = check_runs or {}
        self.commits = commits or {}
        self.pull = pull
        self.created = created if created is not None else {"sha": new_head}
        self.new_head = new_head
        self.calls: list[tuple[str, ...]] = []
        self.page = 0

    def __call__(self, *args: str):
        self.calls.append(args)
        if args[:2] == ("pr", "view"):
            return self.pr
        if args[0] != "api":
            raise AssertionError(f"unexpected gh call: {args}")
        if args[1] == "--method":
            method, endpoint = args[2], args[3]
            if method == "POST" and endpoint.endswith("/git/commits"):
                return self.created
            if method == "PATCH" and "/git/refs/heads/" in endpoint:
                return {"object": {"sha": args[-1].split("=", 1)[1]}}
            raise AssertionError(f"unexpected gh call: {args}")
        endpoint = args[1]
        if "/check-runs?" in endpoint:
            sha = endpoint.split("/commits/", 1)[1].split("/", 1)[0]
            pages = self.check_runs.get(sha) or [{"total_count": 0, "check_runs": []}]
            payload = pages[min(self.page, len(pages) - 1)]
            self.page += 1
            return payload
        if endpoint.endswith(f"/commits/{HEAD}") or endpoint.endswith(f"/commits/{NEW_HEAD}"):
            sha = endpoint.rsplit("/", 1)[1]
            return self.commits.get(sha, {})
        if endpoint.endswith(f"/pulls/{PR}"):
            return self.pull or {}
        raise AssertionError(f"unexpected gh call: {args}")


def _runs(*runs: dict) -> list[dict]:
    return [{"total_count": len(runs), "check_runs": list(runs)}]


@pytest.mark.parametrize("mergeable", ["CONFLICTING", False])
def test_conflicting_pr_fails_at_once_without_waiting_for_checks(mod, mergeable):
    gh = RouteGh(pr={"headRefOid": HEAD, "baseRefName": "main", "mergeable": mergeable, "headRefName": "feature"})
    out = io.StringIO()
    rc = mod.wait_ci(REPO, PR, ["ci"], gh=gh, clock=lambda: 0.0, out=out)
    assert rc == 1
    text = out.getvalue()
    assert f"PR #{PR} of {REPO} conflicts with its base (base main)" in text
    assert "resolve the conflict" in text
    assert not any("/check-runs?" in call[1] for call in gh.calls if len(call) > 1)


def test_fetch_pr_state_parses_mergeable_branch_and_commit_timestamp(mod):
    def gh(*_args):
        return {
            "mergeable": False,
            "headRefName": "feature/x",
            "commits": [{"committedDate": "2026-01-02T03:04:05Z"}],
        }

    state = mod.fetch_pr_state(REPO, PR, gh=gh)
    assert state.mergeable == mod.CONFLICTING
    assert state.head_ref == "feature/x"
    assert state.head_committed_at is not None
    assert mod.fetch_pr_state(REPO, PR, gh=lambda *a: {"mergeable": True}).mergeable == "MERGEABLE"
    assert mod.fetch_pr_state(REPO, PR, gh=lambda *a: {"commits": [{"authoredDate": OLD_DATE}]}).head_committed_at
    with pytest.raises(mod.GhError, match="unexpected payload"):
        mod.fetch_pr_state(REPO, PR, gh=lambda *a: [])


def test_parse_timestamp_handles_naive_invalid_and_non_string(mod):
    assert mod._parse_timestamp("2026-01-01T00:00:00") is not None
    assert mod._parse_timestamp("not a date") is None
    assert mod._parse_timestamp(123) is None


@pytest.mark.parametrize(
    ("payload", "date"),
    [
        ({"commit": {"committer": {"date": OLD_DATE}, "tree": {"sha": "t"}}}, OLD_DATE),
        ({"commit": {"committer": {}, "author": {"date": OLD_DATE}}}, OLD_DATE),
        ({"commit": {"committer": {"date": "bad"}}, "pushed_at": OLD_DATE}, OLD_DATE),
    ],
)
def test_fetch_head_commit_reads_timestamp_and_tree(mod, payload, date):
    commit = mod.fetch_head_commit(REPO, HEAD, gh=lambda *a: payload)
    assert commit.pushed_at == mod._parse_timestamp(date)
    assert commit.tree_sha == ("t" if "tree" in payload.get("commit", {}) else "")


def test_fetch_head_commit_tolerates_errors_and_bad_payloads(mod):
    def fail(*args):
        raise mod.GhError("boom")

    assert mod.fetch_head_commit(REPO, HEAD, gh=fail) == mod.HeadCommit()
    assert mod.fetch_head_commit(REPO, HEAD, gh=lambda *a: []) == mod.HeadCommit()


def test_resolve_head_branch_falls_back_to_the_pulls_api(mod):
    gh = RouteGh(pull={"head": {"ref": "feature/x"}})
    assert mod.resolve_head_branch(REPO, PR, gh=gh) == "feature/x"
    assert mod.resolve_head_branch(REPO, PR, gh=lambda *a: []) == ""
    assert mod.resolve_head_branch(REPO, PR, gh=lambda *a: {"head": None}) == ""

    def fail(*args):
        raise mod.GhError("boom")

    assert mod.resolve_head_branch(REPO, PR, gh=fail) == ""


def test_retrigger_checks_creates_an_empty_commit_and_updates_the_branch(mod):
    calls: list[tuple[str, ...]] = []

    def gh(*args: str):
        calls.append(args)
        if args[1] == "--method" and args[2] == "POST":
            return {"sha": NEW_HEAD}
        return {"object": {"sha": NEW_HEAD}}

    assert mod.retrigger_checks(REPO, HEAD, "feature/x", "tree1", gh=gh) == NEW_HEAD
    assert calls[0][3] == f"repos/{REPO}/git/commits"
    assert "tree=tree1" in calls[0] and f"parents[]={HEAD}" in calls[0]
    assert calls[1][3] == f"repos/{REPO}/git/refs/heads/feature/x"
    assert f"sha={NEW_HEAD}" in calls[1]


def test_retrigger_checks_rejects_missing_inputs_and_bad_response(mod):
    with pytest.raises(mod.GhError, match="head branch is unknown"):
        mod.retrigger_checks(REPO, HEAD, "", "tree", gh=lambda *a: {})
    with pytest.raises(mod.GhError, match="head commit tree is unknown"):
        mod.retrigger_checks(REPO, HEAD, "b", "", gh=lambda *a: {})
    with pytest.raises(mod.GhError, match="no new commit SHA"):
        mod.retrigger_checks(REPO, HEAD, "b", "tree", gh=lambda *a: {})


def test_missing_check_after_grace_is_retriggered_once_and_new_head_is_waited_on(mod):
    old_commit = {"commit": {"committer": {"date": OLD_DATE}, "tree": {"sha": "tree1"}}}
    gh = RouteGh(
        pr={
            "headRefOid": HEAD,
            "baseRefName": "main",
            "mergeable": "MERGEABLE",
            "headRefName": "feature/x",
            "commits": [{"committedDate": OLD_DATE}],
        },
        commits={HEAD: old_commit, NEW_HEAD: old_commit},
        check_runs={
            HEAD: _runs(_run("completed", "success", name="other")),
            NEW_HEAD: _runs(_run("completed", "success", name="other"), _run("completed", "success", name="CodeQL")),
        },
    )
    out = io.StringIO()
    rc = mod.wait_ci(REPO, PR, ["other", "CodeQL"], gh=gh, clock=lambda: 0.0, out=out)
    text = out.getvalue()
    assert rc == 0
    assert "re-triggering checks once with an empty commit on feature/x" in text
    assert f"{HEAD[:12]} -> {NEW_HEAD[:12]}" in text
    assert "missing: CodeQL" in text
    assert "all 2 required checks satisfied" in text
    methods = [call[2] for call in gh.calls if len(call) > 2 and call[1] == "--method"]
    assert methods == ["POST", "PATCH"]


def test_missing_check_still_missing_after_retrigger_fails_by_name(mod):
    old_commit = {"commit": {"committer": {"date": OLD_DATE}, "tree": {"sha": "tree1"}}}
    gh = RouteGh(
        pr={"headRefOid": HEAD, "baseRefName": "main", "mergeable": "MERGEABLE"},
        pull={"head": {"ref": "feature/x"}},
        commits={HEAD: old_commit, NEW_HEAD: old_commit},
        check_runs={
            HEAD: _runs(_run("completed", "success", name="other")),
            NEW_HEAD: _runs(_run("completed", "success", name="other")),
        },
    )
    out = io.StringIO()
    rc = mod.wait_ci(REPO, PR, ["other", "CodeQL"], gh=gh, clock=lambda: 0.0, out=out)
    text = out.getvalue()
    assert rc == 1
    assert text.count("re-triggering checks once") == 1
    assert "required check(s) never started after 5 minutes: CodeQL (missing: no check-run)" in text
    assert "other checks have started" in text


def test_missing_check_uses_clock_age_when_commit_date_is_unknown(mod, monkeypatch):
    monkeypatch.setattr(mod, "MISSING_CHECK_GRACE_S", 10.0)
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    gh = RouteGh(
        pr={"headRefOid": HEAD, "baseRefName": "main", "mergeable": "MERGEABLE", "headRefName": "feature/x"},
        commits={HEAD: {"commit": {"tree": {"sha": "tree1"}}}, NEW_HEAD: {}},
        check_runs={
            HEAD: _runs(_run("completed", "success", name="other")),
            NEW_HEAD: _runs(_run("completed", "success", name="other"), _run("completed", "success", name="CodeQL")),
        },
    )
    out = io.StringIO()
    rc = mod.wait_ci(
        REPO,
        PR,
        ["other", "CodeQL"],
        interval_s=5.0,
        gh=gh,
        clock=lambda: now[0],
        sleep=sleep,
        out=out,
    )
    assert rc == 0
    assert sleeps == [5.0, 5.0]
    assert "re-triggering checks once" in out.getvalue()


def test_missing_check_retrigger_failure_fails_with_missing_names(mod):
    old_commit = {"commit": {"committer": {"date": OLD_DATE}, "tree": {"sha": ""}}}
    gh = RouteGh(
        pr={"headRefOid": HEAD, "baseRefName": "main", "mergeable": "MERGEABLE", "headRefName": "feature/x"},
        commits={HEAD: old_commit},
        check_runs={HEAD: _runs(_run("completed", "success", name="other"))},
    )
    out = io.StringIO()
    rc = mod.wait_ci(REPO, PR, ["other", "CodeQL"], gh=gh, clock=lambda: 0.0, out=out)
    text = out.getvalue()
    assert rc == 1
    assert "re-trigger failed: cannot re-trigger checks: the head commit tree is unknown" in text
    assert "CodeQL (missing: no check-run)" in text
