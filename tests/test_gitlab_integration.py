"""Integration tests against a real GitLab (marker ``gitlab``; ``scripts/gitlab-test-server.sh up``).

Fakes only repeat what their author believes GitLab sends. These tests drive the triggers, the retry reload and
the provider operations the loops use against a real instance. The instance speaks plain http, so the tests give
the provider its base URL; agent runs are replaced by a recorder.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

import fabrikant
from fabrikant import config, retry_chains, scheduler
from fabrikant.hosting.gitlab import GitLabProvider
from fabrikant.steps import human_gate, issue, pr_merge, pr_review
from fabrikant.steps import pr as pr_step

URL_ENV = "FABRIKANT_TEST_GITLAB_URL"
TOKEN_ENV = "FABRIKANT_TEST_GITLAB_TOKEN"
REQUIRED_ENV = "FABRIKANT_TEST_GITLAB_REQUIRED"
_ASYNC_TIMEOUT_S = 180  # forks, diffs and merge checks are computed in the background

pytestmark = pytest.mark.gitlab


def _eventually(check):
    """The first truthy result of ``check`` (GitLab computes much of its state asynchronously)."""
    end = time.monotonic() + _ASYNC_TIMEOUT_S
    while True:
        if result := check():
            return result
        assert time.monotonic() < end, "GitLab did not reach the expected state in time"
        time.sleep(2)


class Instance:
    """The test server: raw API calls for the setup the provider does not offer."""

    def __init__(self, url: str, token: str):
        self.api_url = f"{url.rstrip('/')}/api/v4"
        self.token = token

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        request = urllib.request.Request(
            self.api_url + path,
            method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"PRIVATE-TOKEN": self.token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310 - the configured test server
                return json.loads(response.read() or "{}")
        except urllib.error.HTTPError as e:  # GitLab says why in the body; keep it in the failure
            e.msg = f"{e.msg}: {e.read().decode(errors='replace')[:500]}"
            raise

    def commit(self, project_id: int, branch: str) -> None:
        action = {"action": "create", "file_path": f"{branch}.txt", "content": f"{branch}\n"}
        self.call(
            "POST",
            f"/projects/{project_id}/repository/commits",
            {"branch": branch, "start_branch": "main", "commit_message": branch, "actions": [action]},
        )


@pytest.fixture(scope="module")
def instance() -> Instance:
    url, token = os.environ.get(URL_ENV), os.environ.get(TOKEN_ENV)
    if not (url and token):
        if os.environ.get(REQUIRED_ENV):
            pytest.fail(f"{URL_ENV} and {TOKEN_ENV} are required here ({REQUIRED_ENV})")
        pytest.skip(f"needs a GitLab: {URL_ENV}, {TOKEN_ENV}")
    return Instance(url, token)


@pytest.fixture(scope="module")
def project(instance: Instance) -> dict:
    return instance.call("POST", "/projects", {"name": f"it-{uuid.uuid4().hex[:8]}", "initialize_with_readme": True})


@pytest.fixture
def repo(project: dict) -> str:
    return project["path_with_namespace"]


@pytest.fixture
def provider(instance: Instance, monkeypatch) -> GitLabProvider:
    monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN", instance.token)
    gitlab = GitLabProvider(base_url=instance.api_url)
    for module in (scheduler, retry_chains, pr_step, pr_merge, pr_review, issue, human_gate):
        monkeypatch.setattr(module, "get_provider", lambda repo, spec=None, role="dev": gitlab)
    return gitlab


@pytest.fixture
def fired(monkeypatch) -> list[tuple[str, dict]]:
    runs: list[tuple[str, dict]] = []
    monkeypatch.setattr(fabrikant.scheduler, "_safe_run", lambda n, ln, t, **kw: runs.append((t, kw["initial_vars"])))
    monkeypatch.setattr(fabrikant.scheduler, "loop_run_triggers", lambda n, ln: set())
    return runs


def test_issue_trigger_and_retry(provider, repo, fired):
    label = f"ready-{uuid.uuid4().hex[:6]}"
    wanted = provider.create_issue(repo, "Crash", body="it crashes", labels=[label, "bug"])
    provider.create_issue(repo, "Held", labels=[label, "needs human"])
    trigger = {"repo": repo, "poll": 0, "labels": [label], "exclude_labels": ["needs human"], "reconcile": True}

    fabrikant.Scheduler()._check_issue("p", "l", {}, trigger)

    assert [t for t, _ in fired] == [f"on_issue:#{wanted.number}"]
    assert fired[0][1] == {
        "issue_number": wanted.number,
        "issue_title": "Crash",
        "issue_body": "it crashes",
        "issue_commit_type": "fix",
    }
    key = f"issue:{repo}#{wanted.number}"
    assert retry_chains._attempt_vars(key).vars == fired[0][1]
    provider.edit_issue(repo, wanted.number, state="closed")
    gone = retry_chains._attempt_vars(key)
    assert (gone.vars, gone.dismissed, gone.reason) == (
        None,
        True,
        retry_chains._t("retry_chains.trigger_no_longer_exists"),
    )
    assert retry_chains._attempt_vars(f"issue:{repo}#999999").vars is None


def test_issue_comments_and_labels(provider, repo):
    issue = provider.create_issue(repo, "Talk", labels=["a"])
    provider.create_comment(repo, issue.number, "hello")
    provider.add_labels(repo, issue.number, ["b"])
    provider.remove_label(repo, issue.number, "a")

    assert [c.body for c in provider.list_comments(repo, issue.number) if c.body == "hello"] == ["hello"]
    assert provider.get_issue(repo, issue.number).labels == ["b"]


def test_merge_request_trigger_skips_forks(instance, provider, project, repo, fired):
    label = f"review-{uuid.uuid4().hex[:6]}"
    instance.commit(project["id"], "own")
    own = provider.create_pr(repo, title="Own", head="own", base="main", body="mine")
    group = f"outside-{uuid.uuid4().hex[:6]}"
    instance.call("POST", "/groups", {"name": group, "path": group})
    fork = instance.call("POST", f"/projects/{project['id']}/fork", {"namespace_path": group})
    _eventually(lambda: instance.call("GET", f"/projects/{fork['id']}")["import_status"] == "finished")
    instance.commit(fork["id"], "forked")
    foreign = instance.call(
        "POST",
        f"/projects/{fork['id']}/merge_requests",
        {"source_branch": "forked", "target_branch": "main", "target_project_id": project["id"], "title": "Foreign"},
    )
    for number in (own.number, foreign["iid"]):
        # `add_labels` addresses issues; merge requests are labelled over the API.
        instance.call("PUT", f"/projects/{project['id']}/merge_requests/{number}", {"labels": label})
    trigger = {"repo": repo, "poll": 0, "labels": [label], "reconcile": "head"}

    fabrikant.Scheduler()._check_pr("p", "l", {}, trigger)
    skipping = [v["pr_number"] for _, v in fired]
    fired.clear()
    fabrikant.Scheduler()._check_pr("p", "l", {}, trigger | {"forks": True})

    assert skipping == [own.number]
    assert sorted(v["pr_number"] for _, v in fired) == sorted([own.number, foreign["iid"]])
    values = next(v for _, v in fired if v["pr_number"] == own.number)
    assert (values["pr_title"], values["pr_body"], values["pr_head_ref"]) == ("Own", "mine", "own")
    assert len(values["pr_head_sha"]) == 40 and values["pr_url"] and values["pr_updated_at"]
    assert retry_chains._attempt_vars(f"pr:{repo}#{own.number}").vars["pr_head_sha"] == values["pr_head_sha"]
    fork_result = retry_chains._attempt_vars(f"pr:{repo}#{foreign['iid']}")
    assert (fork_result.vars, fork_result.dismissed) == (None, True)  # retries skip forks too


def test_merge_request_lifecycle(instance, provider, project, repo):
    """What `pr`, `pr_review` and `pr_merge` need from the host."""
    instance.commit(project["id"], "feature")
    created = provider.create_pr(repo, title="Feature", head="feature", base="main", body="")

    assert [pr.number for pr in provider.list_prs(repo, state="open", head="feature")] == [created.number]
    assert "feature.txt" in _eventually(lambda: provider.pr_diff(repo, created.number))
    assert [f.path for f in provider.pr_files(repo, created.number)] == ["feature.txt"]
    assert provider.compare(repo, "main", "feature").ahead_by == 1
    provider.post_review(repo, created.number, event="REQUEST_CHANGES", body="please fix")
    provider.post_review(repo, created.number, event="APPROVE", body="fine")

    _eventually(
        lambda: (
            instance.call("GET", f"/projects/{project['id']}/merge_requests/{created.number}")["detailed_merge_status"]
            == "mergeable"
        )
    )
    provider.merge_pr(repo, created.number)

    merged = _eventually(lambda: (pr := provider.get_pr(repo, created.number)).state == "merged" and pr)
    assert merged.state == "merged"


def test_pr_step_labels_the_merge_request_and_reuses_it(instance, provider, project, repo):
    label = f"auto-{uuid.uuid4().hex[:6]}"
    branch = f"step-{uuid.uuid4().hex[:6]}"
    instance.commit(project["id"], branch)
    step = {"repo": repo, "head": branch, "base": "main", "title": "Step", "body": "", "labels": [label]}

    first_ctx: dict = {}
    first = pr_step._step_pr(first_ctx, step)
    again_ctx: dict = {}
    again = pr_step._step_pr(again_ctx, step)

    assert first["ok"] and again["ok"], (first, again)
    assert again_ctx["pr_number"] == first_ctx["pr_number"]  # the open merge request is found again
    number = int(first_ctx["pr_number"])
    assert provider.get_pr(repo, number).labels == [label]
    # the issue that happens to have the same number stays untouched
    assert not provider.list_issues(repo, state="all", labels=[label])


def _new_merge_request(instance: Instance, provider, project: dict, repo: str, title: str):
    branch = f"{title}-{uuid.uuid4().hex[:6]}"
    instance.commit(project["id"], branch)
    return provider.create_pr(repo, title=title, head=branch, base="main", body="")


def test_pr_merge_step_merges_a_fresh_merge_request(instance, provider, project, repo):
    """No waiting between create and merge: GitLab computes mergeability in the background."""
    created = _new_merge_request(instance, provider, project, repo, "fresh")

    result = pr_merge._step_pr_merge({"pr_number": str(created.number)}, {"repo": repo})

    assert result["ok"], result
    assert _eventually(lambda: (pr := provider.get_pr(repo, created.number)).state == "merged" and pr)


def test_pr_review_step_posts_the_verdict_on_a_merge_request(instance, provider, project, repo, monkeypatch):
    created = _new_merge_request(instance, provider, project, repo, "reviewed")
    verdict = json.dumps({"verdict": "approved", "findings": [], "summary": "fine"})
    prompts: list[str] = []

    def reviewer(ctx, step, emit, backend, prompt):
        prompts.append(prompt)
        return {"ok": True, "output": verdict, "usage": {"total_tokens": 1}}

    monkeypatch.setattr(pr_review, "_step_agent_backend", reviewer)
    ctx = {"project": "p", "loop": "l", "run_id": "r1", "workdir": "/tmp", "pr_number": str(created.number)}

    result = pr_review._step_pr_review(
        ctx, {"repo": repo, "model": "reviewer-model", "max_rounds": 0}, lambda msg: None
    )

    assert result["ok"], result
    assert f"{created.head_ref}.txt" in prompts[0]  # the reviewer is shown which file changed
    notes = [c.body for c in provider.list_pr_comments(repo, created.number)]
    assert any("fine" in note for note in notes), notes


def _escalation_project(projects_dir, tmp_path, repo: str) -> str:
    """A fabrikant project whose escalation step covers ``repo``: the `human_input` request validates its repo
    against the project's specs, so the escalation step needs a project that lists the repository."""
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    (projects_dir / "esc-it.fabrikant.yaml").write_text(
        json.dumps(
            {
                "name": "esc-it",
                "root": str(root),
                "hosting": "gitlab",
                "github": repo,
                "loops": {
                    "l": {"steps": [{"name": "esc", "type": "escalation", "repo": repo, "label": "needs human"}]}
                },
            }
        )
    )
    return "esc-it"


def test_escalation_resumes_on_a_merge_request(instance, provider, project, repo, projects_dir, tmp_path, monkeypatch):
    """A stalled MR becomes a `human_input` request on GitLab; the operator's answer resumes the step and removes
    the label — an issue with the same number must stay out of it."""
    from fabrikant.decisions import service
    from fabrikant.decisions.model import Actor
    from fabrikant.runmodel import DecisionStatus
    from fabrikant.steps import escalation

    project_name = _escalation_project(projects_dir, tmp_path, repo)
    monkeypatch.setattr(escalation, "get_provider", lambda repo, spec=None, role="dev": provider)
    created = _new_merge_request(instance, provider, project, repo, "escalated")
    bystander = provider.create_issue(repo, "Bystander", labels=["needs human"])
    provider.add_pr_labels(repo, created.number, ["needs human"])
    provider.create_pr_comment(repo, created.number, "<!-- fabrikant-escalate kind=stalled -->\nstuck on a test")

    ctx = {"project": project_name, "pr_number": str(created.number)}
    waiting = escalation._step_escalation(ctx, {"repo": repo}, lambda msg: None)
    assert waiting["needs_approval"] and waiting["approval"]["kind"] == "stalled"
    assert "stuck on a test" in waiting["approval"]["why"]

    request_id = waiting["approval"]["decision_request"]
    answered = service.respond(request_id, "the rebase is done, try again", actor=Actor.human("ann", "operator"))
    assert answered.status is DecisionStatus.APPLIED

    resumed = escalation._step_escalation(
        ctx | {escalation.DECISION_CTX: service.get(request_id)}, {"repo": repo}, lambda msg: None
    )
    assert resumed["ok"]
    assert "needs human" not in provider.get_pr(repo, created.number).labels
    assert "needs human" in provider.get_issue(repo, bystander.number).labels


def test_closed_trigger_fires_on_merged_merge_requests(instance, provider, project, repo, fired):
    """`states: [closed]` covers merged merge requests, as GitHub's closed covers merged pull requests."""
    label = f"done-{uuid.uuid4().hex[:6]}"
    created = _new_merge_request(instance, provider, project, repo, "closing")
    provider.add_pr_labels(repo, created.number, [label])
    assert pr_merge._step_pr_merge({"pr_number": str(created.number)}, {"repo": repo})["ok"]
    _eventually(lambda: provider.get_pr(repo, created.number).state == "merged")

    trigger = {"repo": repo, "poll": 0, "labels": [label], "states": ["closed"], "reconcile": True}
    fabrikant.Scheduler()._check_pr("p", "l", {}, trigger)

    assert [v["pr_number"] for _, v in fired] == [created.number]


def _issue_numbered(provider, repo: str, number: int):
    """An issue with ``number`` (created as needed): merge requests and issues are numbered apart."""
    while not any(i.number >= number for i in provider.list_issues(repo, state="all", per_page=100)):
        provider.create_issue(repo, "Filler")
    return provider.get_issue(repo, number)


def test_issue_step_acts_on_the_merge_request(instance, provider, project, repo):
    created = _new_merge_request(instance, provider, project, repo, "issue-step")
    namesake = _issue_numbered(provider, repo, created.number)
    ctx = {"pr_number": str(created.number), "issue_number": str(created.number)}
    step = {"repo": repo, "number": "{pr_number}"}

    labelled = issue._step_issue(ctx, step | {"action": "label", "labels": ["triaged"]})
    closed = issue._step_issue(ctx, step | {"action": "close", "comment": "superseded"})

    assert labelled["ok"] and closed["ok"], (labelled, closed)
    mr = provider.get_pr(repo, created.number)
    assert mr.state == "closed" and "triaged" in mr.labels
    assert any(c.body == "superseded" for c in provider.list_pr_comments(repo, created.number))
    untouched = provider.get_issue(repo, namesake.number)
    assert untouched.state == namesake.state and untouched.labels == namesake.labels
    assert not any(c.body == "superseded" for c in provider.list_comments(repo, namesake.number))


def test_human_gate_reads_the_merge_request(instance, provider, project, repo, monkeypatch):
    branch = f"gate-{uuid.uuid4().hex[:6]}"
    action = {"action": "create", "file_path": "docs/adr/0001-choice.md", "content": "# Choice\n"}
    instance.call(
        "POST",
        f"/projects/{project['id']}/repository/commits",
        {"branch": branch, "start_branch": "main", "commit_message": branch, "actions": [action]},
    )
    created = provider.create_pr(repo, title="Gate", head=branch, base="main", body="")
    monkeypatch.setattr(human_gate, "_step_llm", lambda ctx, step, emit: pytest.fail("ADR change needs no LLM"))

    result = human_gate._step_human_gate({"pr_number": str(created.number)}, {"repo": repo}, lambda msg: None)

    assert result["needs_approval"], result
    assert "docs/adr/0001-choice.md" in result["approval"]["what"]


def test_git_fetch_and_push_authenticate_with_the_gitlab_token(instance, provider, repo, tmp_path, monkeypatch):
    """The project is private: git reaches it only with the token, which the remote URL does not carry."""
    from fabrikant import gitops
    from fabrikant.apicommit import push_branch
    from fabrikant.hosting import spec_context

    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")  # a refused login fails instead of asking
    remote = f"{instance.api_url.removesuffix('/api/v4')}/{repo}.git"
    root = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", remote], check=True)
    branch = f"pushed-{uuid.uuid4().hex[:6]}"

    with spec_context({"hosting": "gitlab", "gitlab_base_url": instance.api_url}):
        gitops._git_fetch(root, "main")
        git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run([*git, "checkout", "-q", "-b", branch, "origin/main"], check=True)
        (root / "pushed.txt").write_text("pushed\n")
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "pushed"], check=True)
        push_branch(root, branch)

    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
    branches = instance.call("GET", f"/projects/{repo.replace('/', '%2F')}/repository/branches/{branch}")
    assert branches["commit"]["id"] == head.strip()
    assert (
        "@"
        not in subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"], capture_output=True, text=True
        ).stdout
    )


# ── ADR 0076, stage 1: verify the unknowns against a real GitLab, before designing around them ──


DEVELOPER_ACCESS = 30  # GitLab access level: Developer may edit issues


def _member(instance: Instance, project: dict) -> tuple[str, Instance]:
    """A second user, Developer on ``project``, with an API client of its own (an impersonation token).

    The test token is root's with the ``api`` scope: enough to create users and their tokens, not to ``Sudo``."""
    name = f"editor-{uuid.uuid4().hex[:6]}"
    user = instance.call(
        "POST",
        "/users",
        {
            "username": name,
            "name": name,
            "email": f"{name}@example.com",
            "password": f"Pw-{uuid.uuid4().hex}!",
            "skip_confirmation": True,
        },
    )
    instance.call(
        "POST", f"/projects/{project['id']}/members", {"user_id": user["id"], "access_level": DEVELOPER_ACCESS}
    )
    expires = (datetime.date.today() + datetime.timedelta(days=2)).isoformat()  # GitLab 16+: tokens must expire
    token = instance.call(
        "POST", f"/users/{user['id']}/impersonation_tokens", {"name": "it", "scopes": ["api"], "expires_at": expires}
    )
    return name, Instance(instance.api_url.removesuffix("/api/v4"), token["token"])


def test_capability_description_edit_authorship(instance, provider, project, repo):
    """The relay authorization gate (ADR 0037 d.7) must prove who wrote the current body.

    GitLab has no ``userContentEdits`` equivalent; description edits are expected to appear only as system notes.
    This verifies that an edit by a *second* user creates a "changed the description" system note that names that
    user (not the issue's author) and a time. If GitLab cannot prove it, relay stays unavailable here (ADR 0076
    consequence)."""
    issue = provider.create_issue(repo, "Brief", body="v1")
    editor, as_editor = _member(instance, project)
    issue_path = f"/projects/{project['id']}/issues/{issue.number}"
    notes_path = f"{issue_path}/notes?per_page=100"
    before = {n["id"] for n in instance.call("GET", notes_path)}
    as_editor.call("PUT", issue_path, {"description": "v2"})
    new = [n for n in instance.call("GET", notes_path) if n["id"] not in before]
    edits = [n for n in new if n.get("system") and "changed the description" in (n.get("body") or "")]
    assert edits, f"editing the description created no system note — the gate cannot prove the body's author: {new}"
    assert len(edits) == 1, f"one edit, several description notes: {edits}"
    note = edits[0]
    assert (note.get("author") or {}).get("username") == editor, f"the note does not name the editor: {note}"
    assert note.get("created_at"), f"description-edit note has no time: {note}"


def test_capability_custom_ref_push(instance, provider, project, repo, tmp_path):
    """The relay ``git-ref`` archive stores the audit trail in a hidden ref ``refs/fabrikant/relay/<N>/audit-<k>``,
    outside ``refs/heads`` and ``refs/tags``. This verifies GitLab accepts such a push and serves it back
    (ADR 0076 stage 1). Checked over git: the REST API reads only branches and tags."""
    from fabrikant import gitops
    from fabrikant.gitops import auth as gitauth
    from fabrikant.hosting import spec_context

    branch = f"capref-{uuid.uuid4().hex[:6]}"
    instance.commit(project["id"], branch)
    head = instance.call("GET", f"/projects/{project['id']}/repository/branches/{branch}")["commit"]["id"]
    ref = f"refs/fabrikant/relay/1/audit-{uuid.uuid4().hex[:6]}"
    remote = f"{instance.api_url.removesuffix('/api/v4')}/{repo}.git"
    root = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", remote], check=True)
    with spec_context({"hosting": "gitlab", "gitlab_base_url": instance.api_url}):
        gitops._git_fetch(root, branch)
        # The remote URL carries no credentials; authenticate the way fabrikant does
        # (Basic auth with the GitLab token via http.<url>.extraHeader).
        env = gitauth.remote_env(root)

        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, env=env)

        push = git("push", "-q", "origin", f"{head}:{ref}")
        listed = git("ls-remote", "origin", ref)
    assert push.returncode == 0, f"GitLab refused the custom ref push: {push.stderr}"
    assert listed.returncode == 0, listed.stderr
    assert listed.stdout.split() == [head, ref], f"GitLab does not serve the pushed ref back: {listed.stdout!r}"


def test_commit_files_updates_an_existing_file_and_creates_a_new_one(instance, provider, project, repo):
    """A target-repo spec change rewrites an existing file: GitLab must get ``update`` for it, not ``create``."""
    main = instance.call("GET", f"/projects/{project['id']}")["default_branch"]
    revision = instance.call("GET", f"/projects/{project['id']}/repository/branches/{main}")["commit"]["id"]
    branch = f"files-{uuid.uuid4().hex[:6]}"
    provider.commit_files(
        repo,
        branch,
        "update spec and add a file",
        [
            {"path": "README.md", "content": "updated\n"},
            {"path": "new.txt", "content": "new\n"},
        ],
        start_branch=main,
        start_sha=revision,
    )
    files = f"/projects/{project['id']}/repository/files"
    existing = instance.call("GET", f"{files}/README.md?ref={branch}")
    new = instance.call("GET", f"{files}/new.txt?ref={branch}")
    assert base64.b64decode(existing["content"]).decode() == "updated\n"
    assert base64.b64decode(new["content"]).decode() == "new\n"


def test_spec_change_opens_a_merge_request_for_an_existing_spec(instance, provider, project, repo, monkeypatch):
    """A target-repo spec change for an existing spec opens its MR on GitLab through ``ensure_pull_request``."""
    from fabrikant.decisions import model, spec_change

    monkeypatch.setattr(spec_change, "_host", lambda req: provider)
    main = provider.default_branch(repo)
    revision = instance.call("GET", f"/projects/{project['id']}/repository/branches/{main}")["commit"]["id"]
    req = model.DecisionRequest(
        id=model.new_request_id(),
        kind=spec_change.KIND,
        source="mcp:1",
        subject={
            "spec": {"project": "p", "source": spec_change.SOURCE_TARGET_REPO, "path": "README.md", "repo": repo},
            "source_revision": revision,
            "content": "updated\n",
            "changes": ["README.md changed"],
        },
        requested_by="mcp:1",
        requested_at="2026-01-01T00:00:00.000000Z",
        project="p",
    )
    ref = spec_change.ensure_pull_request(req)
    assert provider.get_pr(repo, ref["number"]).head_ref == spec_change.branch_name(req)
    files = _eventually(lambda: provider.pr_files(repo, ref["number"]))
    assert [f.path for f in files] == ["README.md"]


def test_sync_tracking_ref_against_gitlab(instance, provider, project, repo, tmp_path, monkeypatch):
    """A re-triggered run asks GitLab whether its work branch exists (issue #323): an existing branch is
    fetched, a missing one is reported as absent (not as an error) and its stale tracking ref is dropped."""
    from fabrikant import gitops
    from fabrikant.hosting import spec_context

    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")  # a refused login fails instead of asking
    branch = f"retrigger-{uuid.uuid4().hex[:6]}"
    instance.commit(project["id"], branch)
    head = instance.call("GET", f"/projects/{project['id']}/repository/branches/{branch}")["commit"]["id"]
    root = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    remote = f"{instance.api_url.removesuffix('/api/v4')}/{repo}.git"
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", remote], check=True)

    def tracking(name: str) -> str:
        p = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{name}"],
            capture_output=True,
            text=True,
        )
        return p.stdout.strip()

    with spec_context({"hosting": "gitlab", "gitlab_base_url": instance.api_url}):
        assert gitops.sync_tracking_ref(root, branch)
        assert tracking(branch) == head
        subprocess.run(["git", "-C", str(root), "update-ref", f"refs/remotes/origin/{branch}-gone", head], check=True)
        assert not gitops.sync_tracking_ref(root, f"{branch}-gone")
    assert tracking(f"{branch}-gone") == ""


def _pr_status(instance: Instance, *args: str) -> dict:
    """Run the packaged pr-status.py as the `review-pr` template does, with the env a shell step of a GitLab run gets."""
    import sys

    env = {
        **os.environ,
        "FABRIKANT_HOSTING": "gitlab",
        "FABRIKANT_GITLAB_BASE_URL": instance.api_url,
        "FABRIKANT_GITLAB_TOKEN": instance.token,
    }
    env.pop("FABRIKANT_REVIEWER_LOGIN", None)
    done = subprocess.run(
        [sys.executable, str(config.SCRIPTS_DIR / "pr-status.py"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_review_pr_escalation_check_then_escalation_step(
    instance, provider, project, repo, projects_dir, tmp_path, monkeypatch
):
    """`review-pr`'s escalation-check finds a stall in the reviewer's notes; the `escalation` loop asks a
    `human_input` request on GitLab and the answer resumes it."""
    from fabrikant.decisions import service
    from fabrikant.decisions.model import Actor
    from fabrikant.runmodel import DecisionStatus
    from fabrikant.steps import escalation

    project_name = _escalation_project(projects_dir, tmp_path, repo)
    monkeypatch.setattr(escalation, "get_provider", lambda repo, spec=None, role="dev": provider)
    created = _new_merge_request(instance, provider, project, repo, "stalled")
    head = provider.get_pr(repo, created.number).head_sha
    # GitLab lists the merge request's commits once it has computed its diff
    assert [c.sha for c in _eventually(lambda: provider.pr_commits(repo, created.number))] == [head]
    for _ in range(2):  # two rounds of changes requested, no commit in between
        provider.create_pr_comment(
            repo, created.number, f"Fix it\n<!-- fabrikant-review verdict=changes_requested sha={head} -->"
        )
    check = ["escalation-check", str(created.number), "--repo", repo, "--stall-rounds", "2", "--escalate"]

    first = _pr_status(instance, *check)
    again = _pr_status(instance, *check)

    assert first["action"] == "escalate" and first["kind"] == "stalled" and first["escalated"] is True, first
    assert again["action"] == "continue"
    assert "needs human" in provider.get_pr(repo, created.number).labels
    ctx = {"project": project_name, "pr_number": str(created.number)}
    waiting = escalation._step_escalation(ctx, {"repo": repo}, lambda msg: None)
    assert waiting["needs_approval"] and waiting["approval"]["kind"] == "stalled"
    request_id = waiting["approval"]["decision_request"]
    answered = service.respond(request_id, "wait for the next release", actor=Actor.human("ann", "operator"))
    assert answered.status is DecisionStatus.APPLIED
    resumed = escalation._step_escalation(
        ctx | {escalation.DECISION_CTX: service.get(request_id)}, {"repo": repo}, lambda msg: None
    )
    assert resumed["ok"] and "needs human" not in provider.get_pr(repo, created.number).labels


def test_pr_status_escalate_and_unsupported_commands(instance, provider, project, repo):
    created = _new_merge_request(instance, provider, project, repo, "builder-escalates")
    escalate = ["escalate", str(created.number), "--repo", repo, "--kind", "scope", "--why", "needs a decision"]

    assert _pr_status(instance, *escalate, "--builder")["escalated"] is True
    assert _pr_status(instance, *escalate)["escalated"] is False
    notes = [c.body for c in provider.list_pr_comments(repo, created.number)]
    assert sum("fabrikant-escalate kind=scope" in body for body in notes) == 1
    with pytest.raises(AssertionError, match="works on GitHub only"):
        _pr_status(instance, "merge-check", str(created.number), "--repo", repo)


# ── The bundled `develop` loop end to end on GitLab ──

STUB_DIR = Path(__file__).parent / "sandbox_stub"  # stand-in `claude` (as in tests/test_develop_runtimes_e2e.py)
ANSWER = "answer = 42"
LINT_CMD = f"grep -q '{ANSWER}' app.py && echo lint-ok"
TEST_CMD = 'test "$(cat app.py)" = "answer = 42" && echo test-ok'
DEVELOP_STEPS = [
    "prepare",
    "changes",
    "autofix",
    "lint",
    "test",
    "ship",
    "pr",
    "review",
    "gate",
    "merge",
    "tier-approval",
]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _develop_project(instance: Instance) -> dict:
    project = instance.call(
        "POST", "/projects", {"name": f"dev-{uuid.uuid4().hex[:8]}", "initialize_with_readme": True}
    )
    action = {"action": "create", "file_path": "app.py", "content": "answer = 0\n"}
    instance.call(
        "POST",
        f"/projects/{project['id']}/repository/commits",
        {"branch": "main", "commit_message": "app", "actions": [action]},
    )
    return project


def _clone(instance: Instance, remote: str, root: Path) -> None:
    """A checkout whose `origin` is the plain URL: fabrikant has to authenticate fetch and push itself."""
    auth = base64.b64encode(f"oauth2:{instance.token}".encode()).decode()
    subprocess.run(
        ["git", "-c", f"http.extraHeader=Authorization: Basic {auth}", "clone", "-q", remote, str(root)],
        check=True,
        capture_output=True,
    )
    for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
        _git(root, "config", key, value)


def test_develop_loop_runs_end_to_end_on_gitlab(instance, projects_dir, runs_dir, tmp_path, monkeypatch):
    """Real engine, template, git remote, merge request, review and merge on GitLab. Stand-ins: the agent CLI and
    the human gate's LLM opinion. Provider and git authentication come from the spec, nothing is patched in."""
    from fabrikant import engine, specs

    project = _develop_project(instance)
    repo = project["path_with_namespace"]
    gitlab = GitLabProvider(base_url=instance.api_url)
    monkeypatch.setenv("FABRIKANT_GITLAB_TOKEN", instance.token)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("PATH", f"{STUB_DIR}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(pr_review, "_HEAD_SYNC_INTERVAL_S", 0)

    def opinion(ctx, step, emit):  # the gate's LLM opinion: not critical
        ctx.update(gate_critical=False, gate_reason="not critical")
        return {"ok": True, "summary": "gate_critical=False"}

    monkeypatch.setattr(human_gate, "_step_llm", opinion)
    root = tmp_path / "checkout"
    _clone(instance, f"{instance.api_url.removesuffix('/api/v4')}/{repo}.git", root)
    (projects_dir / "builder.md").write_text("You are the developer. Make the answer right.\n")
    develop = {
        "use": "develop",
        "with": {
            "repo": repo,
            "prompt_file": "builder.md",
            "lint_cmd": LINT_CMD,
            "test_cmd": TEST_CMD,
            "builder_backend": "claude_code",
            "builder_model": "builder-model",
            "reviewer_backend": "claude_code",
            "reviewer_model": "reviewer-model",
            "review_rounds": 1,
            "skip_blocked": False,  # GitLab has no issue dependencies
        },
    }
    spec = {
        "name": "develop-gitlab",
        "root": str(root),
        "repo": {"branch": "main"},
        "hosting": "gitlab",
        "gitlab_base_url": instance.api_url,
        "loops": {"develop": develop},
    }
    (projects_dir / "develop-gitlab.fabrikant.yaml").write_text(json.dumps(spec))  # JSON is valid YAML
    issue_ = gitlab.create_issue(repo, "Fix the answer", labels=["ready for development"])
    # The template's own trigger picks the issue up (the run itself starts below, in this thread).
    loaded = specs.load_projects()["develop-gitlab"]
    trigger = loaded["loops"]["develop"]["triggers"][0]
    started: list[tuple[str, dict]] = []
    monkeypatch.setattr(scheduler, "_safe_run", lambda n, ln, t, **kw: started.append((t, kw["initial_vars"])))
    monkeypatch.setattr(scheduler, "loop_run_triggers", lambda n, ln: set())
    fabrikant.Scheduler()._check_issue("develop-gitlab", "develop", loaded, trigger)
    assert [t for t, _ in started] == [f"on_issue:#{issue_.number}"]

    rec = engine.run_loop("develop-gitlab", "develop", trigger=started[0][0], initial_vars=started[0][1])

    log = (config.RUNS_DIR / "develop-gitlab" / f"{rec['id']}.log").read_text(encoding="utf-8")
    assert rec["status"] == "needs_approval" and rec["waiting_step"] == "tier-approval", log
    assert [s["name"] for s in rec["steps"]] == DEVELOP_STEPS
    assert all(s["status"] == "pass" for s in rec["steps"][:-1]), log
    branch = f"fabrikant/auto/{issue_.number}"
    (mr,) = gitlab.list_prs(repo, state="all", head=branch)
    assert mr.labels == ["fabrikant-develop"] and f"Closes #{issue_.number}" in mr.body
    merged = _eventually(lambda: (pr := gitlab.get_pr(repo, mr.number)).state == "merged" and pr)
    assert merged.state == "merged"
    content = instance.call("GET", f"/projects/{project['id']}/repository/files/app.py?ref=main")["content"]
    assert base64.b64decode(content).decode().strip() == ANSWER
    # GitLab closes the issue from the merge request's `Closes #N` once it lands on the default branch
    assert _eventually(lambda: gitlab.get_issue(repo, issue_.number).state == "closed")
