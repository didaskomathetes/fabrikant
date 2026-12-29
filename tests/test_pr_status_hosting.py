"""pr-status.py on hosts other than GitHub (ADR 0062): `escalation-check` and `escalate` through the provider."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import pytest
from helpers import load_script

from fabrikant import config
from fabrikant.hosting import Comment, Commit, PullRequest, resolve_kind, subprocess_env

SCRIPT = config.SCRIPTS_DIR / "pr-status.py"
REPO = "group/proj"
REVIEWER = "root"
C1, C2 = "c" * 40, "d" * 40


@pytest.fixture(scope="module")
def mod():
    return load_script(SCRIPT.name, "fabrikant.scripts.pr_status", SCRIPT.parent)


def _note(body: str, *, author: str = REVIEWER, at: str = "2026-12-01T10:00:00.000Z") -> Comment:
    return Comment(id=1, author=author, body=body, created_at=at, url="")


def _verdict(sha: str, verdict: str = "changes_requested", **kw) -> Comment:
    return _note(f"Review\n<!-- fabrikant-review verdict={verdict} sha={sha} -->", **kw)


@dataclass
class _GitLab:
    """Stand-in provider: what escalation-check and escalate read and write on a merge request."""

    notes: list[Comment] = field(default_factory=list)
    commits: list[Commit] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    head: str = C2
    written: list[tuple[str, object]] = field(default_factory=list)
    name: str = "gitlab"

    def get_pr(self, repo, number):
        return PullRequest(number, "t", "", "open", list(self.labels), "https://gl/mr/7", "b", self.head, "main")

    def list_pr_comments(self, repo, number, *, page=1, per_page=100):
        return self.notes[(page - 1) * per_page : page * per_page]

    def pr_commits(self, repo, number):
        return self.commits

    def authenticated_login(self):
        return REVIEWER

    def create_pr_comment(self, repo, number, body):
        self.written.append(("note", body))
        return Comment(id=9, author=REVIEWER, body=body, created_at="", url="")

    def add_pr_labels(self, repo, number, labels):
        self.written.append(("labels", labels))
        self.labels.extend(labels)


@pytest.fixture
def gitlab(mod, monkeypatch):
    host = _GitLab()
    specs: list[dict] = []

    def get_provider(repo, spec=None, role="dev"):
        specs.append(spec or {})
        return host

    monkeypatch.setenv(mod.HOSTING_ENV, "gitlab")
    monkeypatch.setenv(mod.GITLAB_BASE_URL_ENV, "http://127.0.0.1:8929/api/v4")
    monkeypatch.delenv(mod.REVIEWER_LOGIN_ENV, raising=False)
    monkeypatch.setattr(mod, "_import_get_provider", lambda kind: get_provider)
    monkeypatch.setattr(mod, "_gh_text", lambda *a, **kw: pytest.fail(f"gh called: {a}"))
    host.specs = specs  # type: ignore[attr-defined]
    return host


def _stalled(host: _GitLab) -> None:
    host.notes = [_verdict(C1), _verdict(C2, at="2026-12-01T11:00:00.000Z")]
    host.commits = [Commit(C1, "feat: x", ["p"], "2026-12-01T09:00:00+01:00"), Commit(C2, "merge", ["p", "q"], "")]


def test_escalation_check_escalates_a_stalled_merge_request_once(mod, gitlab, capsys):
    _stalled(gitlab)

    assert mod.main(["escalation-check", "7", "--repo", REPO, "--escalate"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert mod.main(["escalation-check", "7", "--repo", REPO, "--escalate"]) == 0
    second = json.loads(capsys.readouterr().out)

    assert first["action"] == "escalate" and first["kind"] == "stalled" and first["escalated"] is True
    assert first["url"] == "https://gl/mr/7"
    assert second["action"] == "continue"  # the label is set now
    assert [kind for kind, _ in gitlab.written] == ["note", "labels"]
    assert str(gitlab.written[0][1]).endswith("<!-- fabrikant-escalate kind=stalled -->")
    assert gitlab.specs[0] == {"hosting": "gitlab", "gitlab_base_url": "http://127.0.0.1:8929/api/v4"}


def test_escalation_check_ignores_markers_of_other_accounts(mod, gitlab, capsys):
    _stalled(gitlab)
    gitlab.notes = [_verdict(C1, author="mallory"), _verdict(C2, author="mallory")]

    assert mod.main(["escalation-check", "7", "--repo", REPO, "--escalate"]) == 0

    assert json.loads(capsys.readouterr().out)["action"] == "continue" and not gitlab.written


def test_escalation_check_fails_when_reviewer_login_unknown(mod, gitlab, monkeypatch):
    _stalled(gitlab)
    monkeypatch.setattr(gitlab, "authenticated_login", lambda: "")

    with pytest.raises(RuntimeError, match="reviewer login unknown"):
        mod.escalation_check(REPO, 7, stall_rounds=2, max_rounds=0, apply=False)
    assert not gitlab.written

    # The explicit override still works when the provider cannot determine its login.
    monkeypatch.setenv(mod.REVIEWER_LOGIN_ENV, REVIEWER)
    assert mod.escalation_check(REPO, 7, stall_rounds=2, max_rounds=0, apply=False)["kind"] == "stalled"


def test_escalation_check_counts_from_the_last_escalation(mod, gitlab):
    _stalled(gitlab)
    gitlab.notes.append(_note("<!-- fabrikant-escalate kind=stalled -->", at="2026-12-01T12:00:00.000+01:00"))

    # 12:00+01:00 is 11:00Z: the second verdict is not after it, so one round is left → no new escalation
    result = mod.escalation_check(REPO, 7, stall_rounds=2, max_rounds=0, apply=False)

    assert result["action"] == "continue"


def test_escalation_check_exhausted_reads_fix_commit_times_across_zones(mod, gitlab, monkeypatch):
    monkeypatch.setenv(mod.REVIEWER_LOGIN_ENV, REVIEWER)
    gitlab.notes = [_verdict(C2, at="2026-12-01T08:30:00Z")]
    message = f"{mod.FIX_COMMIT_PREFIX} round"
    gitlab.commits = [Commit(C1, message, ["p"], "2026-12-01T10:00:00+01:00"), Commit(C2, message, [C1], "")]

    result = mod.escalation_check(REPO, 7, stall_rounds=2, max_rounds=1, apply=False)

    # 10:00+01:00 = 09:00Z, after the budget start (none): both fix commits count
    assert result["kind"] == "exhausted"


def test_escalate_on_gitlab_is_idempotent_and_keeps_the_kind_rules(mod, gitlab):
    assert mod.escalate(REPO, 7, "blocked", "stuck", builder=True)["escalated"] is True
    assert mod.escalate(REPO, 7, "blocked", "again")["escalated"] is False
    with pytest.raises(ValueError, match="unknown escalation kind"):
        mod.escalate(REPO, 7, "stalled", "x", builder=True)
    assert gitlab.labels == ["needs human"]


@pytest.mark.parametrize("cmd", ["merge-check", "threads", "post-review", "new-comments"])
def test_github_only_commands_fail_clearly_elsewhere(mod, gitlab, capsys, tmp_path, cmd):
    extra = ["--payload", str(tmp_path / "p.json")] if cmd == "post-review" else []

    assert mod.main([cmd, "7", "--repo", REPO, *extra]) == mod.EX_USAGE

    err = capsys.readouterr().err
    assert f"{cmd} works on GitHub only" in err and "escalation-check, escalate" in err


@pytest.mark.parametrize(
    ("repo", "hosting", "kind"),
    [
        ("o/r", "", "github"),
        ("https://github.com/o/r", "", "github"),
        ("https://gitlab.example.org/g/p", "", "gitlab"),
        ("git@gitlab.example.org:g/p.git", "", "gitlab"),
        ("o/r", "GitLab", "gitlab"),
    ],
)
def test_hosting_kind(mod, monkeypatch, repo, hosting, kind):
    monkeypatch.setenv(mod.HOSTING_ENV, hosting)

    assert mod.hosting_kind(repo) == kind


@pytest.mark.parametrize(
    ("repo", "spec"),
    [
        ("o/r", {"hosting": "github"}),
        ("o/r", {"hosting": "gitlab"}),
        ("https://github.com/o/r", {}),
        ("https://github.com:443/o/r", {}),
        ("https://user:token@github.com/o/r", {}),
        ("ssh://git@github.com/o/r.git", {}),
        ("ssh://git@ssh.github.com:443/o/r.git", {}),
        ("https://gitlab.example.org/g/p", {}),
        ("https://gitlab.example.org:8443/g/p", {}),
        ("o/r", {}),
        ("o/r", {"github": "https://gitlab.example.org:8443/g/p"}),
        ("https://gitlab.example.org/g/p", {"hosting": "github"}),
    ],
)
def test_hosting_kind_agrees_with_resolve_kind(mod, monkeypatch, repo, spec):
    for key in (mod.HOSTING_ENV, mod.GITLAB_HOST_ENV, mod.GITLAB_BASE_URL_ENV):
        monkeypatch.delenv(key, raising=False)
    for key, value in subprocess_env(spec).items():
        monkeypatch.setenv(key, value)

    assert mod.hosting_kind(repo) == resolve_kind(repo, spec)


def test_github_needs_no_provider(mod, monkeypatch):
    monkeypatch.delenv(mod.HOSTING_ENV, raising=False)
    monkeypatch.setattr(mod, "_import_get_provider", lambda kind: pytest.fail("no import on GitHub"))

    assert mod.hosting_provider("o/r") is None


def test_hosting_provider_builds_fabrikants_provider(mod, monkeypatch):
    monkeypatch.setenv(mod.HOSTING_ENV, "gitlab")
    monkeypatch.setenv(mod.GITLAB_HOST_ENV, "gitlab.example.org")
    monkeypatch.delenv(mod.GITLAB_BASE_URL_ENV, raising=False)

    provider = mod.hosting_provider("g/p")

    assert provider.name == "gitlab" and provider.parse_repo("g/p").host == "gitlab.example.org"


def test_missing_package_is_a_clear_error(mod, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_fabrikant(name, *args, **kwargs):
        if name.startswith("fabrikant.hosting"):
            raise ImportError("No module named 'fabrikant.hosting'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_fabrikant)
    monkeypatch.setattr(mod.sys, "path", list(mod.sys.path))

    with pytest.raises(SystemExit, match="gitlab needs the fabrikant package"):
        mod._import_get_provider("gitlab")


@pytest.mark.parametrize(
    ("stamp", "utc"),
    [
        ("2026-12-01T10:00:00.123Z", "2026-12-01T10:00:00Z"),
        ("2026-12-01T11:00:00+01:00", "2026-12-01T10:00:00Z"),
        ("2026-12-01T10:00:00", "2026-12-01T10:00:00Z"),
        ("", ""),
    ],
)
def test_utc(mod, stamp, utc):
    assert mod._utc(stamp) == utc


@pytest.mark.parametrize("password", ["sec/ret", "12/sec"])
def test_hosting_kind_stops_on_a_url_without_a_readable_host(mod, monkeypatch, password):
    monkeypatch.delenv("FABRIKANT_HOSTING", raising=False)
    with pytest.raises(SystemExit, match="no readable host") as exc:
        mod.hosting_kind(f"https://bot:{password}@gitlab.example.org/g/p")
    assert "sec" not in str(exc.value)
