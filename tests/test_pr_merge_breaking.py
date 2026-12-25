"""Breaking-change detection and direct squash-merge text for ``pr_merge`` (issue #993)."""

from __future__ import annotations

import pytest

from fabrikant.hosting import (
    Commit,
    GitHubProvider,
    GitLabProvider,
    HostingNotSupported,
    PullRequest,
)
from fabrikant.hosting import gitlab as gitlab_mod
from fabrikant.steps import pr_merge
from fabrikant.steps import pr_merge_breaking as breaking

SHA1, SHA2, SHA3 = "111111111111", "222222222222", "333333333333"


def _commit(sha: str, message: str, parents: list[str] | None = None) -> Commit:
    return Commit(sha=sha, message=message, parents=parents or [], committed_at="")


def _pr(
    title: str = "feat: x",
    body: str = "",
    head: str = "h" * 40,
    *,
    head_ref: str = "b",
    from_fork: bool | None = None,
) -> PullRequest:
    return PullRequest(
        7,
        title,
        body,
        "open",
        [],
        "https://host/o/r/pull/7",
        head_ref,
        head,
        "main",
        raw={"mergeable_state": "clean"},
        from_fork=from_fork,
    )


class _Host:
    """Fake provider with explicit squash title/message support."""

    def __init__(
        self,
        prs: list[PullRequest] | None = None,
        commits: list[Commit] | None = None,
        commits_exc: Exception | None = None,
    ):
        self.prs = list(prs or [_pr()])
        self.commits = list(commits or [])
        self.commits_exc = commits_exc
        self.merged: list[dict[str, object]] = []
        self.deleted: list[str] = []
        self.commit_reads = 0

    def get_pr(self, repo, number):
        return self.prs.pop(0) if len(self.prs) > 1 else self.prs[0]

    def delete_branch(self, repo, branch):
        self.deleted.append(branch)

    def default_branch(self, repo):
        return "main"

    def pr_commits(self, repo, number):
        self.commit_reads += 1
        if self.commits_exc is not None:
            raise self.commits_exc
        return self.commits

    def merge_pr(
        self, repo, number, *, method="squash", sha=None, commit_title=None, commit_message=None
    ) -> PullRequest:
        self.merged.append(
            {
                "method": method,
                "sha": sha,
                "commit_title": commit_title,
                "commit_message": commit_message,
            }
        )
        return PullRequest(
            7, "x", "", "closed", [], "https://host/m", "b", sha or "h" * 40, "main", raw={"merged": True}
        )


class _LegacyHost(_Host):
    """Fake provider whose ``merge_pr`` predates the squash title/message keywords."""

    def merge_pr(self, repo, number, *, method="squash", sha=None) -> PullRequest:  # pyright: ignore[reportIncompatibleMethodOverride]
        return super().merge_pr(repo, number, method=method, sha=sha)


def _run(
    monkeypatch,
    host,
    step: dict | None = None,
    *,
    emit_lines: list[str] | None = None,
    ctx: dict | None = None,
) -> dict:
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.setattr(pr_merge, "get_provider", lambda repo: host)
    emit = emit_lines.append if emit_lines is not None else None
    run_ctx = ctx if ctx is not None else {}
    run_ctx.setdefault("pr_number", "7")
    return pr_merge._step_pr_merge(
        run_ctx, {"repo": "o/r", "update_branch_checks_timeout": 0, **(step or {})}, emit=emit
    )


# ---------------------------------------------------------------- detection


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("feat!: drop old API", True),
        ("fix(api)!: change shape", True),
        ("feat: add thing", False),
        ("not conventional!: x", False),
        ("chore(deps): bump", False),
    ],
)
def test_commit_subject_breaking_marker(message, expected):
    assert breaking.commit_breaking_info(message).breaks is expected


def test_footer_runs_to_end_of_paragraph_and_accepts_both_tokens():
    body = (
        "Details.\n\n"
        "BREAKING CHANGE: remove old API\n"
        "and its replacement path\n\n"
        "Refs: #12\n"
        "BREAKING-CHANGE: second paragraph"
    )
    texts = breaking.footer_texts(body)
    assert texts == ("remove old API\nand its replacement path", "second paragraph")


def test_pr_text_markers_from_title_bang_or_body_footer():
    assert breaking.pr_text_breaking_info("fix!: x", "").breaks is True
    assert breaking.pr_text_breaking_info("fix: x", "").breaks is False
    assert breaking.pr_text_breaking_info("fix: x", "BREAKING CHANGE: old").breaks is True
    assert breaking.pr_text_breaking_info("Drop old! API: x", "").breaks is True
    assert breaking.pr_text_breaking_info("No colon but ! here", "").breaks is False
    assert breaking.pr_text_breaking_info("fix: x! after colon", "").breaks is False


def test_breaking_commits_order_footers_dedupe_and_subject_fallback():
    commits = [
        _commit(SHA1, "feat!: first"),
        _commit(SHA2, "fix: second\n\nBREAKING CHANGE: shared"),
        _commit(SHA3, "refactor: third\n\nBREAKING CHANGE: shared\n\nBody."),
    ]
    found = breaking.breaking_commits(commits)
    assert [(c.sha, i.subject) for c, i in found] == [
        (SHA1, "feat!: first"),
        (SHA2, "fix: second"),
        (SHA3, "refactor: third"),
    ]
    assert breaking.breaking_footers(found) == ["feat!: first", "shared"]
    assert breaking.breaking_footer_text(*found[1]) == "shared"
    assert breaking.breaking_footer_text(*found[0]) == "feat!: first"


def test_append_footers_and_mark_subject():
    assert breaking.append_breaking_footers("", []) == ""
    assert breaking.append_breaking_footers("body", []) == "body"
    assert breaking.append_breaking_footers("body", ["a", "b"]) == "body\n\nBREAKING CHANGE: a\nBREAKING CHANGE: b"
    assert breaking.append_breaking_footers("", ["a"]) == "BREAKING CHANGE: a"
    assert breaking.mark_subject_breaking("fix: x") == ("fix!: x", True)
    assert breaking.mark_subject_breaking("feat(api): x") == ("feat(api)!: x", True)
    assert breaking.mark_subject_breaking("feat!: x") == ("feat!: x", True)
    assert breaking.mark_subject_breaking("Update docs") == ("Update docs", False)
    assert breaking.mark_subject_breaking("fix: x\n\nbody") == ("fix!: x\n\nbody", True)
    assert (
        breaking.breaking_footer_text(_commit("sha", "BREAKING CHANGE:"), breaking.BreakingInfo("", False, ("",))) == ""
    )


# ---------------------------------------------------------------- hosting adapters


def test_github_pr_commits_oldest_first_with_messages_and_pagination(monkeypatch):
    pages: list[object] = [
        [
            {
                "sha": f"s{i}",
                "commit": {"message": f"msg {i}", "committer": {"date": "2026-01-01T00:00:00Z"}},
                "parents": [{"sha": "p"}],
            }
            for i in range(100)
        ],
        [
            {
                "sha": "last",
                "commit": {"message": "feat: last", "committer": {"date": "2026-01-02T00:00:00Z"}},
                "parents": [],
            }
        ],
    ]
    seen: list[str] = []

    def fake_api(self, method, path, payload=None):
        seen.append(path)
        return pages.pop(0)

    monkeypatch.setattr(GitHubProvider, "_api", fake_api)
    commits = GitHubProvider().pr_commits("o/r", 4)
    assert len(commits) == 101
    assert commits[0].sha == "s0" and commits[0].message == "msg 0" and commits[0].parents == ["p"]
    assert commits[-1].sha == "last" and commits[-1].message == "feat: last"
    assert seen == ["/repos/o/r/pulls/4/commits?per_page=100&page=1", "/repos/o/r/pulls/4/commits?per_page=100&page=2"]


def test_github_pr_commits_non_list_returns_empty(monkeypatch):
    monkeypatch.setattr(GitHubProvider, "_api", lambda self, method, path, payload=None: {"message": "nope"})
    assert GitHubProvider().pr_commits("o/r", 4) == []


def test_github_merge_pr_passes_squash_title_and_message():
    monkeypatch = pytest.MonkeyPatch()
    payloads: list[dict[str, object] | None] = []

    def fake_api(self, method, path, payload=None):
        payloads.append(payload)
        return {"number": 7, "merged": True}

    monkeypatch.setattr(GitHubProvider, "_api", fake_api)
    GitHubProvider().merge_pr("o/r", 7, commit_title="T", commit_message="B")
    GitHubProvider().merge_pr("o/r", 7)
    monkeypatch.undo()
    assert payloads == [
        {"merge_method": "squash", "commit_title": "T", "commit_message": "B"},
        {"merge_method": "squash"},
    ]


def test_gitlab_merge_pr_passes_squash_commit_message(monkeypatch):
    payloads: list[dict[str, object] | None] = []
    monkeypatch.setattr(GitLabProvider, "_wait_for_merge_status", lambda self, ref, number: None)
    monkeypatch.setattr(GitLabProvider, "get_pr", lambda self, ref, number: _pr())
    monkeypatch.setattr(
        gitlab_mod.GitLabProvider,
        "_request",
        lambda self, method, path, payload=None, **kw: payloads.append(payload) or {},
    )
    provider = GitLabProvider()
    provider.merge_pr("o/r", 7, commit_title="T", commit_message="B")
    provider.merge_pr("o/r", 7)
    assert payloads == [{"squash_commit_message": "T\n\nB"}, {}]


# ---------------------------------------------------------------- step behaviour


def test_direct_squash_uses_pr_text_as_edited_at_merge_time(monkeypatch):
    host = _Host(prs=[_pr("feat: old", "old body"), _pr("feat: new", "new body")])
    res = _run(monkeypatch, host, {"breaking_mismatch": "pr"})
    assert res["ok"] is True
    assert host.merged == [{"method": "squash", "sha": None, "commit_title": "feat: new", "commit_message": "new body"}]
    assert host.commit_reads == 1


def test_agreement_merges_pr_text_unchanged(monkeypatch):
    host = _Host(commits=[_commit(SHA1, "feat: x")])
    res = _run(monkeypatch, host, {"breaking_mismatch": "pr"})
    assert res["ok"] is True
    assert host.merged[0]["commit_title"] == "feat: x"
    host2 = _Host(prs=[_pr("feat!: x", "BREAKING CHANGE: old")], commits=[_commit(SHA1, "feat!: x")])
    res2 = _run(monkeypatch, host2, {"breaking_mismatch": "pr"})
    assert res2["ok"] is True
    assert host2.merged[0]["commit_title"] == "feat!: x"
    host3 = _Host(prs=[_pr("feat!: x", "BREAKING CHANGE: old")])
    _run(monkeypatch, host3, {"breaking_mismatch": "pr"})
    assert host3.merged[0]["commit_title"] == "feat!: x"


def test_mismatch_pr_ignores_breaking_commits_and_reports(monkeypatch):
    lines: list[str] = []
    host = _Host(commits=[_commit(SHA1, "feat!: drop")])
    res = _run(monkeypatch, host, {"breaking_mismatch": "pr"}, emit_lines=lines)
    assert res["ok"] is True
    assert host.merged[0]["commit_title"] == "feat: x"
    assert SHA1[:12] in res["output"] and "feat!: drop" in res["output"]
    assert "PR text marks a breaking change: no" in res["output"]
    assert any("ignored" in line for line in lines)


def test_mismatch_commits_marks_title_and_appends_deduplicated_footers(monkeypatch):
    lines: list[str] = []
    commits = [
        _commit(SHA1, "feat!: first"),
        _commit(SHA2, "fix: second\n\nBREAKING CHANGE: api"),
        _commit(SHA3, "chore: third\n\nBREAKING CHANGE: api"),
    ]
    host = _Host(prs=[_pr("fix: x", "body")], commits=commits)
    res = _run(monkeypatch, host, {"breaking_mismatch": "commits"}, emit_lines=lines)
    assert res["ok"] is True
    call = host.merged[0]
    assert call["commit_title"] == "fix!: x"
    assert call["commit_message"] == "body\n\nBREAKING CHANGE: feat!: first\nBREAKING CHANGE: api"
    assert SHA1[:12] in res["output"] and "feat!: first" in res["output"]
    assert not any("not a Conventional" in line for line in lines)


def test_mismatch_commits_leaves_nonconventional_title_and_logs(monkeypatch):
    lines: list[str] = []
    host = _Host(prs=[_pr("Update docs", "body")], commits=[_commit(SHA1, "fix!: api")])
    res = _run(monkeypatch, host, {"breaking_mismatch": "commits"}, emit_lines=lines)
    assert res["ok"] is True
    assert host.merged[0]["commit_title"] == "Update docs"
    assert host.merged[0]["commit_message"] == "body\n\nBREAKING CHANGE: fix!: api"
    assert any("not a Conventional" in line for line in lines)


def test_mismatch_fail_is_outcome_and_does_not_merge(monkeypatch):
    host = _Host(commits=[_commit(SHA1, "feat!: drop"), _commit(SHA2, "fix: also")])
    res = _run(monkeypatch, host, {"breaking_mismatch": "fail"})
    assert res["ok"] is False and res["failure_kind"] == "outcome"
    assert SHA1[:12] in res["summary"] and "feat!: drop" in res["summary"]
    assert host.merged == []
    assert SHA1[:12] in res["output"]


def test_legacy_host_still_checks_but_merges_without_pr_text(monkeypatch):
    lines: list[str] = []
    host = _LegacyHost(commits=[_commit(SHA1, "feat!: drop")])
    res = _run(monkeypatch, host, {"breaking_mismatch": "pr"}, emit_lines=lines)
    assert res["ok"] is True
    assert host.merged[0]["commit_title"] is None
    assert host.commit_reads == 1
    assert any("cannot set a squash commit title/message" in line for line in lines)
    assert SHA1[:12] in res["output"]


def test_unreadable_commits_skip_check_and_use_pr_text(monkeypatch):
    lines: list[str] = []
    host = _Host(prs=[_pr("fix: text", "body")], commits_exc=HostingNotSupported("gitlab: pr_commits"))
    res = _run(monkeypatch, host, {"breaking_mismatch": "pr"}, emit_lines=lines)
    assert res["ok"] is True
    assert host.merged[0]["commit_title"] == "fix: text"
    assert any("breaking check skipped" in line for line in lines)
    assert "breaking check skipped" in res["output"]


@pytest.mark.parametrize("method", ["merge", "rebase"])
def test_other_methods_pass_no_title_or_message(monkeypatch, method):
    host = _Host(commits=[_commit(SHA1, "feat!: drop")])
    res = _run(monkeypatch, host, {"method": method})
    assert res["ok"] is True
    assert host.merged == [{"method": method, "sha": None, "commit_title": None, "commit_message": None}]
    assert host.commit_reads == 0


def test_accepts_keyword_handles_uninspectable_and_var_keyword():
    assert pr_merge._accepts_keyword(object(), "x") is False
    assert pr_merge._accepts_keyword(lambda **kw: None, "x") is True


def test_unknown_breaking_mismatch_fails_at_runtime(monkeypatch):
    host = _Host()
    res = _run(monkeypatch, host, {"breaking_mismatch": "bogus"})
    assert res["ok"] is False and res["failure_kind"] == "environment"
    assert "breaking_mismatch" in res["summary"]


def test_unset_mismatch_mode_leaves_the_text_to_the_host(monkeypatch):
    lines: list[str] = []
    host = _Host(commits=[_commit(SHA1, "feat!: drop")])
    res = _run(monkeypatch, host, emit_lines=lines)
    assert res["ok"] is True and not res.get("needs_approval")
    assert host.merged[0]["commit_title"] is None and host.merged[0]["commit_message"] is None
    assert any("ignored" in line for line in lines)


def test_ask_pause_keeps_the_work_branch_with_default_delete_branch(monkeypatch):
    pr = _pr("feat: x", "body", head_ref="work", from_fork=False)
    host = _Host(prs=[pr], commits=[_commit(SHA1, "feat!: drop")])
    res = _run(monkeypatch, host, {"breaking_mismatch": "ask"}, ctx={"branch": "work"})
    assert res["ok"] is True and res["needs_approval"] is True
    assert host.deleted == []


def test_ask_pauses_without_merging_and_lists_commits_and_title(monkeypatch):
    lines: list[str] = []
    host = _Host(
        prs=[_pr("feat: x", "body")],
        commits=[_commit(SHA1, "feat!: drop\n\nBREAKING CHANGE: old api")],
    )
    ctx: dict = {}
    res = _run(monkeypatch, host, {"breaking_mismatch": "ask"}, emit_lines=lines, ctx=ctx)
    assert res["ok"] is True and res["needs_approval"] is True
    assert host.merged == []
    what = res["approval"]["what"]
    assert SHA1[:12] in what and "feat!: drop" in what and "old api" in what
    assert "feat: x" in what and res["approval"]["pr_title"] == "feat: x"
    assert res["approval"]["head_sha"] == "h" * 40
    assert SHA1[:12] in res["output"] and "feat!: drop" in res["output"]
    assert "PR text marks a breaking change: no" in res["output"]
    assert ctx[pr_merge.BREAKING_MISMATCH_CHECKED_CTX].startswith(f"7:{'h' * 40}:{SHA1}")
    assert any("waiting for a decision" in line for line in lines)


def test_ask_resumed_approved_as_is_merges_unchanged_and_records_note(monkeypatch):
    lines: list[str] = []
    host = _Host(prs=[_pr("feat: x", "body")], commits=[_commit(SHA1, "feat!: drop")])
    ctx: dict = {}
    first = _run(monkeypatch, host, {"breaking_mismatch": "ask"}, ctx=ctx)
    assert first["needs_approval"] is True
    ctx["decision_note"] = "confirmed no break"
    res = _run(monkeypatch, host, {"breaking_mismatch": "ask"}, emit_lines=lines, ctx=ctx)
    assert res["ok"] is True and res.get("needs_approval") is None
    assert host.merged[0]["commit_title"] == "feat: x"
    assert host.merged[0]["commit_message"] == "body"
    assert "confirmed no break" in res["output"] and "confirmed no break" in res["summary"]
    assert any("confirmed no break" in line for line in lines)
    assert SHA1[:12] in res["output"] and "PR text marks a breaking change: no" in res["output"]


def test_ask_resumed_after_pr_text_correction_merges_re_read_text_unchanged(monkeypatch):
    host = _Host(prs=[_pr("feat: x", "body")], commits=[_commit(SHA1, "feat!: drop")])
    ctx: dict = {}
    assert _run(monkeypatch, host, {"breaking_mismatch": "ask"}, ctx=ctx)["needs_approval"] is True
    host.prs = [_pr("feat!: x", "body\n\nBREAKING CHANGE: old api")]
    ctx["decision_note"] = "fixed"
    res = _run(monkeypatch, host, {"breaking_mismatch": "ask"}, ctx=ctx)
    assert res["ok"] is True and res.get("needs_approval") is None
    assert host.merged[0]["commit_title"] == "feat!: x"
    assert host.merged[0]["commit_message"] == "body\n\nBREAKING CHANGE: old api"
    assert "PR text marks a breaking change: yes" in res["output"]


def test_ask_asks_again_for_a_new_breaking_commit(monkeypatch):
    host = _Host(prs=[_pr("feat: x", "body")], commits=[_commit(SHA1, "feat!: drop")])
    ctx: dict = {}
    assert _run(monkeypatch, host, {"breaking_mismatch": "ask"}, ctx=ctx)["needs_approval"] is True
    host.commits = [_commit(SHA1, "feat!: drop"), _commit(SHA2, "fix!: another")]
    res = _run(monkeypatch, host, {"breaking_mismatch": "ask"}, ctx=ctx)
    assert res["needs_approval"] is True and host.merged == []
    assert SHA2[:12] in res["approval"]["what"] and "fix!: another" in res["approval"]["what"]
    assert ctx[pr_merge.BREAKING_MISMATCH_CHECKED_CTX].endswith(f"{SHA1},{SHA2}")


# ---------------------------------------------------------------- engine gate behaviour


def _engine_project(projects_dir, tmp_path, *, delete_branch: bool = False) -> str:
    delete = "" if delete_branch else ", delete_branch: false"
    (projects_dir / "askproj.fabrikant.yaml").write_text(
        f"""name: askproj
root: {tmp_path}
github: o/r
loops:
  s:
    steps:
      - {{name: merge, type: pr_merge, repo: o/r, pr: "{{pr_number}}", breaking_mismatch: ask{delete}}}
"""
    )
    return "askproj"


def _engine_host(monkeypatch, host) -> None:
    from fabrikant import hosting

    monkeypatch.setattr(pr_merge, "get_provider", lambda repo: host)
    monkeypatch.setattr(hosting, "get_provider", lambda repo, spec=None, role="dev": host)


def test_ask_gate_request_lists_commits_and_rejecting_ends_run_without_merging(
    runs_dir, projects_dir, tmp_path, monkeypatch
):
    from fabrikant.decisions import service
    from fabrikant.decisions.model import Actor
    from fabrikant.decisions.runlink import waiting_on
    from fabrikant.engine import run_loop

    monkeypatch.setenv("FABRIKANT_LANG", "en")
    name = _engine_project(projects_dir, tmp_path)
    host = _Host(
        prs=[_pr("feat: x", "body")],
        commits=[_commit(SHA1, "feat!: drop\n\nBREAKING CHANGE: old api")],
    )
    _engine_host(monkeypatch, host)
    paused = run_loop(name, "s", initial_vars={"pr_number": "7"})
    assert paused["status"] == "needs_approval" and host.merged == []
    request_id = waiting_on(paused)
    assert request_id
    subject = service.get(request_id).subject
    assert subject["pr_title"] == "feat: x"
    assert subject["head_sha"] == "h" * 40
    assert all(text in subject["what"] for text in (SHA1[:12], "feat!: drop", "old api", "feat: x"))

    service.respond(request_id, "reject", "not merging", actor=Actor.human("ann", "operator"))
    ended = run_loop(name, "s", resume_id=paused["id"])
    assert ended["status"] == "rejected" and ended.get("rejected_by") == "ann"
    assert host.merged == []


def test_ask_gate_approved_as_is_merges_unchanged_and_records_note(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant.decisions import service
    from fabrikant.decisions.model import Actor
    from fabrikant.decisions.runlink import waiting_on
    from fabrikant.engine import run_loop

    monkeypatch.setenv("FABRIKANT_LANG", "en")
    name = _engine_project(projects_dir, tmp_path)
    host = _Host(prs=[_pr("feat: x", "body")], commits=[_commit(SHA1, "feat!: drop")])
    _engine_host(monkeypatch, host)
    paused = run_loop(name, "s", initial_vars={"pr_number": "7"})
    assert paused["status"] == "needs_approval"
    service.respond(waiting_on(paused), "approve", "confirmed no break", actor=Actor.human("ann", "operator"))
    resumed = run_loop(name, "s", resume_id=paused["id"])
    assert resumed["status"] == "pass"
    assert host.merged[0]["commit_title"] == "feat: x" and host.merged[0]["commit_message"] == "body"
    assert resumed["vars"]["decision_note"] == "confirmed no break"
    assert "confirmed no break" in resumed["steps"][0]["summary"]


def test_ask_gate_approved_after_pr_text_correction_merges_corrected_text(
    runs_dir, projects_dir, tmp_path, monkeypatch
):
    from fabrikant.decisions import service
    from fabrikant.decisions.model import Actor
    from fabrikant.decisions.runlink import waiting_on
    from fabrikant.engine import run_loop

    monkeypatch.setenv("FABRIKANT_LANG", "en")
    name = _engine_project(projects_dir, tmp_path)
    host = _Host(prs=[_pr("feat: x", "body")], commits=[_commit(SHA1, "feat!: drop")])
    _engine_host(monkeypatch, host)
    paused = run_loop(name, "s", initial_vars={"pr_number": "7"})
    assert paused["status"] == "needs_approval"
    host.prs = [_pr("feat!: x", "body\n\nBREAKING CHANGE: old api")]
    service.respond(waiting_on(paused), "approve", "fixed text", actor=Actor.human("ann", "operator"))
    resumed = run_loop(name, "s", resume_id=paused["id"])
    assert resumed["status"] == "pass"
    assert host.merged[0]["commit_title"] == "feat!: x"
    assert host.merged[0]["commit_message"] == "body\n\nBREAKING CHANGE: old api"
    assert resumed["vars"]["decision_note"] == "fixed text"


def test_ask_gate_pause_keeps_the_work_branch_with_default_delete_branch(runs_dir, projects_dir, tmp_path, monkeypatch):
    from fabrikant.decisions import service
    from fabrikant.decisions.model import Actor
    from fabrikant.decisions.runlink import waiting_on
    from fabrikant.engine import run_loop

    monkeypatch.setenv("FABRIKANT_LANG", "en")
    name = _engine_project(projects_dir, tmp_path, delete_branch=True)
    # A repo-less run sets the branch variable to "-"; matching the PR head makes a stray deletion observable.
    pr = _pr("feat: x", "body", head_ref="-", from_fork=False)
    host = _Host(prs=[pr], commits=[_commit(SHA1, "feat!: drop")])
    _engine_host(monkeypatch, host)
    paused = run_loop(name, "s", initial_vars={"pr_number": "7"})
    assert paused["status"] == "needs_approval" and host.merged == []
    assert host.deleted == []

    service.respond(waiting_on(paused), "approve", "confirmed no break", actor=Actor.human("ann", "operator"))
    resumed = run_loop(name, "s", resume_id=paused["id"])
    assert resumed["status"] == "pass"
    assert host.deleted == ["-"]


def test_breaking_gate_what_omits_whole_entries_and_names_the_remaining_count(monkeypatch):
    commits = [_commit(f"{i:012d}", f"feat!: change {i}\n\nBREAKING CHANGE: " + "x" * 180) for i in range(40)]
    host = _Host(prs=[_pr("feat: x", "body")], commits=commits)
    res = _run(monkeypatch, host, {"breaking_mismatch": "ask"})
    what = res["approval"]["what"]
    assert len(what) <= pr_merge._BREAKING_REQUEST_MAX_CHARS
    lines = what.splitlines()
    assert lines[0].startswith("pr_merge: breaking change mismatch")
    assert "more breaking commit(s) not listed" in lines[-1]
    assert all("(breaking footer: " in line and line.endswith("x)") for line in lines[1:-1])
    shown = len(lines) - 2
    assert f"and {len(commits) - shown} more" in lines[-1]

    huge = _Host(
        prs=[_pr("feat: x", "body")],
        commits=[_commit(SHA1, "feat!: drop\n\nBREAKING CHANGE: " + "y" * 3000)],
    )
    what_huge = _run(monkeypatch, huge, {"breaking_mismatch": "ask"})["approval"]["what"]
    assert len(what_huge) <= pr_merge._BREAKING_REQUEST_MAX_CHARS
    assert what_huge.splitlines()[-1].endswith("and 1 more breaking commit(s) not listed")

    long_title = _Host(
        prs=[_pr("feat: " + "t" * 3000, "body")],
        commits=[_commit(SHA1, "feat!: drop")],
    )
    what_title = _run(monkeypatch, long_title, {"breaking_mismatch": "ask"})["approval"]["what"]
    assert len(what_title) <= pr_merge._BREAKING_REQUEST_MAX_CHARS
    assert what_title.splitlines()[-1].endswith("and 1 more breaking commit(s) not listed")


def test_spec_schema_validates_breaking_mismatch():
    from fabrikant.specs.schema import validate_spec

    def errors(value: str) -> list[str]:
        return validate_spec(
            {"loops": {"l": {"steps": [{"type": "pr_merge", "repo": "o/r", "breaking_mismatch": value}]}}}
        )

    assert (
        not errors("host") and not errors("ask") and not errors("pr") and not errors("commits") and not errors("fail")
    )
    assert errors("bogus")
