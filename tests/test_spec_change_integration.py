"""``spec_change`` decision requests, end to end (ADR 0078, "Stage 3: ``spec_change``").

Integration tests: the real decision service and SQL run store, the real spec loading and validation, the chat
copilot's ``create_spec_change`` tool (function calling through ``POST /api/chat`` with a stub LLM), the HTTP API, the
startup reconciliation, the server's pull-request mirror and the migration of old JSON proposals. Only the code host
is a stand-in (:class:`FakeHost`, a registered hosting provider holding branches and pull requests in memory).

a. ``PROJECTS_DIR``: the copilot asks → a human approves in fabrikant → the file is written (a ``.bak`` kept); a
   rejection needs a note, and the note reaches the copilot's next suggestion as a trusted ``<human_decision>``;
b. a stale ``base_hash`` is refused at creation, and a spec that moves on before the approval makes the request stale;
c. a secret the change introduces is refused (a kept masked secret is not);
d. a target repository: the request opens a pull request with the complete spec; fabrikant refuses a response; a
   merge on the host → ``applied``, a close → ``rejected``; a crash before the pull request is completed by the mirror;
e. a crash between approval and write: startup reconciliation writes, records an earlier write, or fails a request
   whose spec moved on;
f. old JSON proposals become requests at server start, once.
"""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import SERVER_POLL_INTERVAL_S
from helpers import not_none

from fabrikant import auth, chat, config, llm, spec_proposals, specs
from fabrikant.copilot import scope as copilot_scope
from fabrikant.copilot import tools
from fabrikant.decisions import service, spec_change, store
from fabrikant.decisions.model import Actor, RequestConflict, RequestInvalid
from fabrikant.hosting import registry
from fabrikant.hosting.base import BaseProvider, PullRequest, RepoRef
from fabrikant.runmodel import DecisionStatus
from fabrikant.secrets import MASKED_VALUE

S = DecisionStatus
OPERATOR = Actor.human("ann", "operator")
SECRET = "ghp_" + "Q1w2E3r4T5y6U7i8O9p0A1s2D3f4G5h6J7k8"
NEW_TOKEN = "ghp_" + "Z0x9C8v7B6n5M4l3K2j1H0g9F8d7S6a5P4o3"
REPO = "o/target"
LINT = {"lint": {"steps": [{"type": "shell", "cmd": "ruff check"}]}}


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setenv("FABRIKANT_LANG", "en")
    monkeypatch.setenv("FABRIKANT_AUTH", "local")  # the copilot's tools exist only for logged-in users
    monkeypatch.delenv(spec_change.KUBERNETES_ENV, raising=False)


ANN = auth.Principal("ann", auth.OPERATOR)


def test_a_viewer_cannot_ask_for_a_change_an_operator_can(project):
    """RBAC in the registry (ADR 0030): create_spec_change needs operator; the request names the session user."""
    refused = _ask("p", {"loops": LINT}, role=auth.VIEWER)
    assert "create_spec_change" in refused["error"]
    assert service.list_requests(store.Query(kind="spec_change")).items == []
    req = service.get(_ask("p", {"loops": LINT}, role=auth.OPERATOR)["id"])
    assert (req.source, req.requested_by) == ("chat:ada", "chat:ada")


def test_the_tool_checks_the_role_itself_also_outside_the_registry(project):
    """The MCP app may reach the tool function without the registry's check: the function refuses a viewer (and a
    call without a chat principal) on its own."""
    from mcp.server.mcpserver.exceptions import ToolError

    from fabrikant import mcp_server

    h = specs.spec_hash(project)
    patch = mcp_server.SpecPatch(description="d")
    with pytest.raises(ToolError, match="create_spec_change"), copilot_scope.acting(_scope(role=auth.VIEWER)):
        tools.create_spec_change("p", h, patch, "why")
    with pytest.raises(ToolError):
        tools.create_spec_change("p", h, patch, "why")  # no chat principal at all
    assert service.list_requests(store.Query(kind="spec_change")).items == []
    with copilot_scope.acting(_scope(role=auth.OPERATOR)):
        assert tools.create_spec_change("p", h, patch, "why")["status"] == "pending"


def test_the_tool_link_uses_the_public_url_when_configured(project, monkeypatch):
    from fabrikant import mcp_server

    monkeypatch.setenv("FABRIKANT_PUBLIC_URL", " https://fab.example/ ")
    h = specs.spec_hash(project)
    with copilot_scope.acting(_scope(role=auth.OPERATOR)):
        out = tools.create_spec_change("p", h, mcp_server.SpecPatch(description="d"), "why")
    assert out["link"] == f"https://fab.example/#/requests/{out['id']}"


def test_a_request_never_writes_outside_the_projects_directory(project, tmp_path):
    """A subject whose path leaves PROJECTS_DIR (forged in the store) is stale, never written."""
    import dataclasses

    req = service.get(_ask("p", {"loops": LINT})["id"])
    outside = config.PROJECTS_DIR.parent / "outside.fabrikant.yaml"
    outside.write_text(req.subject["base"])
    forged = dataclasses.replace(
        req,
        subject={**req.subject, "spec": {**req.subject["spec"], "path": "../outside.fabrikant.yaml"}},
    )
    kind = spec_change.SpecChange()
    with pytest.raises(spec_change.SubjectStale, match="outside"):
        kind.apply(forged)
    assert outside.read_text() == req.subject["base"]
    assert kind.stale_reason(forged) and kind.find_applied(forged) is None
    root = dataclasses.replace(req, subject={**req.subject, "spec": {**req.subject["spec"], "path": ""}})
    with pytest.raises(spec_change.SubjectStale):
        kind.apply(root)


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def project(projects_dir, tmp_path) -> Path:
    """A PROJECTS_DIR spec with a secret in it (to see it kept, masked, never introduced)."""
    root = tmp_path / "root"
    root.mkdir()
    spec = projects_dir / "p.fabrikant.yaml"
    spec.write_text(
        f"name: p\nroot: {root}\n# the build loop\nloops:\n  build:\n    steps:\n      - type: shell\n"
        f"        cmd: make\n        env:\n          API_TOKEN: {SECRET}\n"
    )
    return spec


def _scope(user: str = "ada", role: str = auth.OPERATOR) -> copilot_scope.ChatScope:
    """A logged-in user's chat scope, as the chat builds it (tools narrowed to the role)."""
    return copilot_scope.for_user(auth.Principal(user, role), "c", tools.tools_for(role), float("inf"))


def _ask(
    project: str,
    patch: dict,
    *,
    base_hash: str | None = None,
    reason: str = "lint before build",
    role: str = auth.OPERATOR,
) -> dict:
    """The copilot's tool, as function calling runs it for a logged-in user with ``role``."""
    h = base_hash or json.loads(tools.call("get_spec", {"project": project}, _scope(role=role)).text)["_hash"]
    args = {"project": project, "base_hash": h, "patch": patch, "reason": reason}
    result = tools.call("create_spec_change", args, _scope(role=role))
    return {"error": result.text} if result.error else json.loads(result.text)


# ---------------------------------------------------------------- a. PROJECTS_DIR: approve writes, reject needs a note


def test_approve_writes_the_reviewed_spec(project):
    before = project.read_text()
    asked = _ask("p", {"loops": LINT})
    req = service.get(asked["id"])
    assert (req.status, req.source, req.requested_by) == (S.PENDING, "chat:ada", "chat:ada")
    assert project.read_text() == before  # asking writes nothing

    detail = service.detail(req.id)
    review = detail["review"]
    assert any(ln.startswith("+  lint:") for ln in review["diff"])
    assert "ruff check" in review["content"] and "# the build loop" in review["content"]
    assert SECRET not in json.dumps(detail["review"])  # the kept secret is masked in the review
    assert detail["response_refused"] == "" and review["decided_on_host"] is False

    decided = service.respond(req.id, "approve", "ok", actor=OPERATOR)

    assert decided.status is S.APPLIED and decided.decided_by == "ann"
    assert project.read_text() == req.subject["content"]
    assert specs.spec_hash(project) == req.subject["result_hash"]
    assert SECRET in project.read_text()  # the secret the change kept is still there
    assert project.with_name(project.name + ".bak").read_text() == before
    assert "lint" in not_none(specs.load_project("p"))["loops"]


def test_reject_needs_a_note_and_the_note_steers_the_next_suggestion(project, stub_llm):
    req = service.get(_ask("p", {"loops": LINT})["id"])
    with pytest.raises(RequestInvalid):
        service.respond(req.id, "reject", "", actor=OPERATOR)
    service.respond(req.id, "reject", "keep lint out of p, CI runs it", actor=OPERATOR)
    stub_llm.script = [{"content": "understood"}]

    assert chat._chat("add a lint loop to p", tool_user=ANN) == "understood"

    system = stub_llm.requests[0]["messages"][0]["content"]
    assert f'name="{req.id}"' in system and "<human_decision nonce=" in system
    assert "keep lint out of p, CI runs it" in system
    assert "Outcome: rejected" in system
    # The agent-written reason is untrusted context after the block, never inside it.
    block = system[system.index("<human_decision") : system.index("</human_decision>")]
    assert "lint before build" not in block and "lint before build" in system


def test_agents_never_respond(project):
    req = service.get(_ask("p", {"loops": LINT})["id"])
    for actor in (_scope().actor, Actor.agent("mcp:1"), Actor.machine("api:token")):
        with pytest.raises(Exception):  # noqa: B017 — RequestForbidden: agents and machines never respond
            service.respond(req.id, "approve", "", actor=actor)
    assert service.get(req.id).status is S.PENDING


def test_the_api_creates_and_a_human_decides(project, live_server, clean_token, monkeypatch):
    monkeypatch.setenv("FABRIKANT_AUTH", "none")  # the local operator (ADR 0078 decision 5): the API, not the chat
    url = live_server()
    h = specs.spec_hash(project)
    body = {"kind": "spec_change", "project": "p", "subject": {"base_hash": h, "patch": {"description": "via API"}}}
    created = _post(f"{url}/api/decision-requests", body)
    assert created["status"] == "pending"
    detail = json.loads(urllib.request.urlopen(f"{url}/api/decision-requests/{created['id']}").read())
    assert detail["kind"] == "spec_change" and "+description: via API" in detail["review"]["diff"]
    out = _post(f"{url}/api/decision-requests/{created['id']}/respond", {"response": "approve"})
    assert out["request"]["status"] == "applied"
    assert "description: via API" in project.read_text()


# ---------------------------------------------------------------- b. a stale base_hash


def test_a_stale_base_hash_is_refused_at_creation(project):
    old = specs.spec_hash(project)
    project.write_text(project.read_text() + "description: moved on\n")
    asked = _ask("p", {"loops": LINT}, base_hash=old)
    assert "changed since it was read" in asked["error"]


def test_a_spec_that_moves_on_before_the_approval_makes_it_stale(project):
    req = service.get(_ask("p", {"loops": LINT})["id"])
    project.write_text(project.read_text() + "description: edited by hand\n")

    decided = service.respond(req.id, "approve", None, actor=OPERATOR)

    assert decided.status is S.STALE and "changed since it was read" in (decided.result or "")
    assert "lint" not in project.read_text()


def test_reading_a_spec_change_whose_spec_moved_on_stores_it_stale(project):
    req = service.get(_ask("p", {"loops": LINT})["id"])
    project.write_text(project.read_text() + "description: edited by hand\n")

    detail = service.detail(req.id)

    assert detail["status"] == "stale" and "changed since it was read" in detail["stale_reason"]
    with pytest.raises(RequestConflict):
        service.respond(req.id, "approve", None, actor=OPERATOR)
    assert "lint" not in project.read_text()


# ---------------------------------------------------------------- c. secrets


PASSWORD = "hunter2-" + "x" * 12  # matches no secret pattern: only its key says it is a secret


def test_an_agent_reads_a_spec_change_without_the_spec_texts(project):
    """H3: `get_decision_request` (the chat tool and the stdio MCP) gives an agent the masked review and the metadata,
    never `subject.base`/`subject.content` — the texts hold secrets under keys the agent masking cannot see inside a
    text (`DB_PASSWORD: …`)."""
    from fabrikant import mcp_server

    project.write_text(
        project.read_text().replace("    steps:\n", f"    env:\n      DB_PASSWORD: {PASSWORD}\n    steps:\n", 1)
    )
    req_id = _ask("p", {"description": "lint first"})["id"]
    assert PASSWORD in service.get(req_id).subject["base"]  # stored whole, as the human reviews it

    via_chat = json.loads(tools.call("get_decision_request", {"request_id": req_id}, _scope()).text)
    via_mcp = mcp_server.get_decision_request(req_id)
    for got in (via_chat, via_mcp):
        text = json.dumps(got)
        assert PASSWORD not in text and SECRET not in text
        assert not {"base", "content"} & got["subject"].keys()
        assert got["subject"]["base_hash"] and got["subject"]["result_hash"] and got["subject"]["changes"]
        assert any("description: lint first" in ln for ln in got["review"]["diff"])
        assert "DB_PASSWORD: [REDACTED]" in got["review"]["content"]


def test_a_new_secret_is_refused_a_kept_masked_one_is_not(project):
    refused = _ask(
        "p", {"loops": {"build": {"steps": [{"type": "shell", "cmd": "make", "env": {"API_TOKEN": NEW_TOKEN}}]}}}
    )
    assert "secret" in refused["error"] and NEW_TOKEN not in refused["error"]
    in_a_comment = _ask("p", {"description": f"token {NEW_TOKEN}"})
    assert "secret" in in_a_comment["error"]

    # The copilot read the spec masked and sends the step back with the mask, unchanged, beside a new one: the spec's
    # own value is kept.
    step = {"type": "shell", "cmd": "make", "env": {"API_TOKEN": MASKED_VALUE}}
    kept = _ask("p", {"loops": {"build": {"steps": [step, {"type": "shell", "cmd": "make -j4"}]}}})
    req = service.get(kept["id"])
    assert SECRET in req.subject["content"] and "make -j4" in req.subject["content"]
    # An unnamed step whose other fields changed is not provably the same step: its mask is refused, not guessed.
    edited = _ask("p", {"loops": {"build": {"steps": [{**step, "cmd": "make -j4"}]}}})
    assert "re-enter" in edited["error"]
    reference = _ask(
        "p", {"loops": {"build": {"steps": [{"type": "shell", "cmd": "make", "env": {"API_TOKEN": "${API_TOKEN}"}}]}}}
    )
    assert "id" in reference  # a reference is not a secret, and removing the literal is allowed


# ---------------------------------------------------------------- d. a target repository: the pull request decides


class FakeHost(BaseProvider):
    """A code host in memory: branches with files, pull requests."""

    name = "spechost"

    def __init__(self) -> None:
        self.branches: dict[str, dict[str, str]] = {"main": {}}
        self.prs: dict[int, PullRequest] = {}
        self.commits: list[tuple[str, str, list[dict]]] = []
        #: The commit each branch was started from (``start_sha``), and the branches deleted.
        self.starts: dict[str, str | None] = {}
        self.deleted: list[str] = []
        self.comments: list[tuple[int, str]] = []

    def parse_repo(self, ref):
        owner, _, name = ref.partition("/")
        return RepoRef("host.example", owner, name)

    def has_credentials(self) -> bool:
        return True

    def default_branch(self, ref):
        return "main"

    def commit_files(self, ref, branch, message, files, *, author=None, start_branch=None, start_sha=None):
        if branch not in self.branches:
            self.starts[branch] = start_sha
        self.branches.setdefault(branch, dict(self.branches.get(start_branch or "", {})))
        self.branches[branch].update({f["path"]: f["content"] for f in files})
        self.commits.append((branch, message, files))
        return "c" * 40

    def create_pr(self, ref, *, title, head, base, body=""):
        number = len(self.prs) + 1
        self.prs[number] = PullRequest(
            number, title, body, "open", [], f"https://host.example/{ref}/pull/{number}", head, "h" * 40, base
        )
        return self.prs[number]

    def list_prs(self, ref, *, state="open", labels=None, head=None, page=1, per_page=100):
        branch = (head or "").partition(":")[2]
        return [p for p in self.prs.values() if not branch or p.head_ref == branch]

    def get_pr(self, ref, number):
        return self.prs[number]

    def delete_branch(self, ref, branch):
        self.branches.pop(branch, None)
        self.deleted.append(branch)

    def create_comment(self, ref, number, body):
        self.comments.append((number, body))

    def edit_pr(self, ref, number, *, title=None, body=None, state=None, state_reason=None, duplicate_issue_id=None):
        if state:
            self.prs[number].state = state

    def finish(self, number: int, *, merged: bool, by: str) -> None:
        pr = self.prs[number]
        pr.state = "closed"
        pr.raw = {"merged": merged, "merged_by" if merged else "closed_by": {"login": by}, "merge_commit_sha": "m" * 40}

    def create_issue(self, ref, title, body="", labels=None):
        raise NotImplementedError

    def get_issue(self, ref, number):
        raise NotImplementedError

    def edit_issue(self, ref, number, *, title=None, body=None, state=None, state_reason=None, duplicate_issue_id=None):
        raise NotImplementedError

    def merge_pr(self, ref, number, *, method="squash", sha=None):
        raise NotImplementedError


@pytest.fixture
def target(tmp_path, monkeypatch):
    """A target repository (a git checkout with ``.fabrikant/fabrikant.yaml``) on the search path, on FakeHost."""
    fake = FakeHost()
    snapshot = dict(registry._REGISTRY)
    registry.register_provider("spechost", lambda repo, spec, role: fake, replace=True)
    repo = tmp_path / "target"
    (repo / ".fabrikant").mkdir(parents=True)
    (repo / ".fabrikant" / "fabrikant.yaml").write_text(
        f"name: t\nroot: {repo}\nhosting: spechost\ngithub: {REPO}\nloops:\n  build:\n    steps:\n"
        "      - {type: shell, cmd: make}\n"
    )
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "i",
        ],
        check=True,
    )
    monkeypatch.setenv(config.PROJECTS_PATH_ENV, str(repo))
    yield fake
    registry._REGISTRY.clear()
    registry._REGISTRY.update(snapshot)


def test_target_repo_opens_a_pull_request_and_mirrors_the_merge(target):
    req = service.get(_ask("t", {"loops": LINT})["id"])

    assert req.subject["spec"] == {
        "project": "t",
        "source": "target_repo",
        "path": ".fabrikant/fabrikant.yaml",
        "repo": REPO,
    }
    assert len(req.subject["source_revision"]) == 40
    branch = spec_change.BRANCH_PREFIX + req.id
    assert target.branches[branch][".fabrikant/fabrikant.yaml"] == req.subject["content"]  # the complete spec
    assert f"Fabrikant-Decision: {req.id}" in target.commits[0][1]
    assert req.context["pull_request"] == {"number": 1, "url": f"https://host.example/{REPO}/pull/1", "branch": branch}

    detail = service.detail(req.id)
    assert detail["review"]["decided_on_host"] is True and "pull/1" in detail["response_refused"]
    with pytest.raises(RequestConflict, match="pull request"):
        service.respond(req.id, "approve", None, actor=OPERATOR)
    assert spec_change.mirror_pull_requests() == []  # still open: nothing to mirror

    target.finish(1, merged=True, by="maintainer")
    (mirrored,) = spec_change.mirror_pull_requests()

    assert mirrored.status is S.APPLIED and mirrored.decided_by == "host:maintainer"
    assert "pull/1" in (mirrored.note or "") and "mmmmmmmmmmmm" in (mirrored.result or "")
    assert spec_change.mirror_pull_requests() == []  # once


def test_target_repo_close_rejects(target):
    req = service.get(_ask("t", {"description": "x"})["id"])
    target.finish(1, merged=False, by="maintainer")
    (mirrored,) = spec_change.mirror_pull_requests()
    assert mirrored.id == req.id
    assert mirrored.status is S.REJECTED and mirrored.decided_by == "host:maintainer"
    assert "closed" not in (mirrored.result or "") and "pull/1" in (mirrored.note or "")


def test_target_repo_crash_before_the_pull_request_is_completed_once(target, monkeypatch):
    calls = []
    real = spec_change.SpecChange.on_created
    monkeypatch.setattr(spec_change.SpecChange, "on_created", lambda self, req: calls.append(req.id))  # "crashed"
    req = service.get(_ask("t", {"description": "x"})["id"])
    assert calls == [req.id] and not target.prs and "pull_request" not in req.context
    monkeypatch.setattr(spec_change.SpecChange, "on_created", real)

    spec_change.mirror_pull_requests()
    spec_change.mirror_pull_requests()

    assert len(target.prs) == 1  # the branch derived from the request id is the idempotency key
    assert service.get(req.id).context["pull_request"]["number"] == 1


def test_target_repo_host_failure_at_creation_fails_the_request(target, monkeypatch):
    monkeypatch.setattr(FakeHost, "create_pr", lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("host down")))
    asked = _ask("t", {"description": "x"})
    req = service.get(asked["id"])
    assert req.status is S.FAILED and "host down" in (req.result or "")
    branch = spec_change.BRANCH_PREFIX + req.id
    assert target.deleted == [branch] and branch not in target.branches  # no branch left behind


def test_target_repo_branches_from_the_revision_the_spec_was_read_at(target):
    """M3: the pull request's branch starts at `source_revision`, not at the default branch's head, so a newer
    upstream change to the spec is not reverted: the host merges three ways and shows a conflict."""
    req = service.get(_ask("t", {"description": "x"})["id"])
    branch = spec_change.BRANCH_PREFIX + req.id
    assert len(req.subject["source_revision"]) == 40
    assert target.starts[branch] == req.subject["source_revision"]


def test_a_passing_host_failure_at_creation_keeps_the_request_pending(target, monkeypatch, caplog):
    """The host does not answer when the pull request is opened: the request stays pending (not final), the branch
    is cleaned up, and the mirror opens the pull request once the host is back."""
    import urllib.error

    down = lambda self, *a, **k: (_ for _ in ()).throw(urllib.error.URLError("connection refused"))  # noqa: E731
    real = FakeHost.create_pr
    monkeypatch.setattr(FakeHost, "create_pr", down)
    req = service.get(_ask("t", {"description": "x"})["id"])
    assert req.status is S.PENDING and "pull_request" not in req.context
    assert target.deleted == [spec_change.BRANCH_PREFIX + req.id]

    assert spec_change.mirror_pull_requests(clock=lambda: 0.0) == []  # still down: logged, backed off
    assert "connection refused" in caplog.text and req.id in caplog.text
    monkeypatch.setattr(FakeHost, "create_pr", real)
    spec_change.mirror_pull_requests(clock=lambda: 1.0)  # within the backoff: not asked
    assert not target.prs
    spec_change.mirror_pull_requests(clock=lambda: spec_change.MIRROR_BACKOFF_FIRST_S + 1)
    assert service.get(req.id).context["pull_request"]["number"] == 1


def test_the_mirror_backs_off_doubling_and_logs(target, monkeypatch, caplog):
    import urllib.error

    req = service.get(_ask("t", {"description": "x"})["id"])
    asked = []

    def down(self, ref, number):
        asked.append(number)
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(FakeHost, "get_pr", down)
    first = spec_change.MIRROR_BACKOFF_FIRST_S
    for now in (0.0, first - 1, first, first + 1, 3 * first - 1, 3 * first):
        spec_change.mirror_pull_requests(clock=lambda now=now: now)
    assert asked == [1, 1, 1]  # at 0, after 30 s, after another 60 s
    assert caplog.text.count(req.id) == 3 and "3 in a row" in caplog.text


def test_a_host_that_refuses_the_pull_request_for_good_fails_the_request_in_the_mirror(target, monkeypatch):
    calls = []
    monkeypatch.setattr(spec_change.SpecChange, "on_created", lambda self, req: calls.append(req.id))  # "crashed"
    req = service.get(_ask("t", {"description": "x"})["id"])
    monkeypatch.setattr(FakeHost, "create_pr", lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("no fork")))

    (failed,) = spec_change.mirror_pull_requests()

    assert failed.id == req.id and failed.status is S.FAILED and "no fork" in (failed.result or "")


def test_withdrawing_closes_the_pull_request_with_a_comment(target, monkeypatch):
    req = service.get(_ask("t", {"description": "x"})["id"])
    withdrawn = service.withdraw(req.id, actor=OPERATOR)
    assert withdrawn.status is S.WITHDRAWN and target.prs[1].state == "closed"
    assert target.comments and target.comments[0][0] == 1 and req.id in target.comments[0][1]
    assert withdrawn.context["pull_request"]["closed"] is True

    # The host was down at the withdrawal: the mirror closes it later, once.
    other = service.get(_ask("t", {"description": "y"})["id"])
    real = FakeHost.edit_pr
    monkeypatch.setattr(FakeHost, "edit_pr", lambda *a, **k: (_ for _ in ()).throw(TimeoutError("down")))
    assert service.withdraw(other.id, actor=OPERATOR).status is S.WITHDRAWN
    assert target.prs[2].state == "open"
    monkeypatch.setattr(FakeHost, "edit_pr", real)
    spec_change.mirror_pull_requests()
    assert target.prs[2].state == "closed" and service.get(other.id).context["pull_request"]["closed"] is True


# ---------------------------------------------------------------- e. reconciler after a crash


def _approved_crashed(req_id: str) -> None:
    """Record the approval as the response does, as if the process died before the write (no live owner)."""
    store.decision_store().transition(
        req_id,
        S.APPROVED,
        expect=[S.PENDING],
        decided_by="ann",
        decided_at=store.utc_now(),
        response="approve",
        effect_started_at="2000-01-01T00:00:00.000000Z",
        effect_owner="gone:1:1",
    )


def test_recovery_writes_an_interrupted_approval(project):
    req = service.get(_ask("p", {"loops": LINT})["id"])
    _approved_crashed(req.id)

    (settled,) = service.recover()

    assert settled.status is S.APPLIED
    assert specs.spec_hash(project) == req.subject["result_hash"]


def test_recovery_records_a_write_that_happened(project):
    req = service.get(_ask("p", {"loops": LINT})["id"])
    _approved_crashed(req.id)
    project.write_text(req.subject["content"])  # written before the crash, not recorded
    mtime = project.stat().st_mtime_ns

    (settled,) = service.recover()

    assert settled.status is S.APPLIED and project.stat().st_mtime_ns == mtime  # not written again
    assert not project.with_name(project.name + ".bak").exists()


def test_recovery_fails_a_request_whose_spec_moved_on(project):
    req = service.get(_ask("p", {"loops": LINT})["id"])
    _approved_crashed(req.id)
    project.write_text(project.read_text() + "description: edited meanwhile\n")

    (settled,) = service.recover()

    assert settled.status is S.FAILED and "lint" not in project.read_text()


# ---------------------------------------------------------------- f. migration of the old JSON proposals


def _old_proposal(pid: str, base_hash: str, patch: dict, status: str = "pending") -> Path:
    directory = config.STATE_DIR / spec_proposals.PROPOSALS_SUBDIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{pid}.json"
    record = {
        "id": pid,
        "project": "p",
        "base_hash": base_hash,
        "patch": patch,
        "proposed_by": "mcp",
        "created": "2026-01-01T00:00:00",
        "status": status,
    }
    path.write_text(json.dumps(record))
    return path


def test_old_proposals_become_requests_once(project):
    current = specs.spec_hash(project)
    _old_proposal("20260101T000000Z-aaaaaaaaaaaa", current, {"loops": LINT})
    _old_proposal("20260101T000000Z-bbbbbbbbbbbb", "0" * 64, {"description": "stale"})
    _old_proposal("20260101T000000Z-cccccccccccc", current, {"description": "decided"}, status="applied")

    done = {m.proposal_id: m for m in spec_proposals.migrate_pending()}

    migrated = done["20260101T000000Z-aaaaaaaaaaaa"]
    req = service.get(migrated.request_id)
    assert (req.kind, req.status, req.source, req.project) == ("spec_change", S.PENDING, "mcp", "p")
    assert req.context["migrated_from"] == "20260101T000000Z-aaaaaaaaaaaa"
    assert "changed since it was read" in done["20260101T000000Z-bbbbbbbbbbbb"].reason
    assert "20260101T000000Z-cccccccccccc" not in done  # decided records stay an archive
    decided = config.STATE_DIR / spec_proposals.PROPOSALS_SUBDIR / spec_proposals.DECIDED_SUBDIR
    records = {p.stem: json.loads(p.read_text()) for p in decided.glob("*.json")}
    assert records["20260101T000000Z-aaaaaaaaaaaa"]["status"] == "migrated"
    assert records["20260101T000000Z-aaaaaaaaaaaa"]["request_id"] == req.id
    assert records["20260101T000000Z-bbbbbbbbbbbb"]["status"] == "rejected"

    assert spec_proposals.migrate_pending() == []  # idempotent
    page = service.list_requests(store.Query(kind="spec_change"))
    assert [r.id for r in page.items] == [req.id]


def test_a_crash_between_creating_and_archiving_makes_no_second_request(project, monkeypatch):
    """The request was created, then the process died before the proposal file was archived: the next start finds
    the request by `context.migrated_from` and only archives the file."""
    path = _old_proposal("20260101T000000Z-dddddddddddd", specs.spec_hash(project), {"loops": LINT})
    archive = spec_proposals._archive
    monkeypatch.setattr(spec_proposals, "_archive", lambda *a: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        spec_proposals.migrate_pending()
    assert path.exists()
    first = service.list_requests(store.Query(kind="spec_change")).items
    monkeypatch.setattr(spec_proposals, "_archive", archive)  # the next start

    done = spec_proposals.migrate_pending()

    assert [r.id for r in service.list_requests(store.Query(kind="spec_change")).items] == [r.id for r in first]
    assert [(m.proposal_id, m.request_id) for m in done] == [("20260101T000000Z-dddddddddddd", first[0].id)]
    assert not path.exists()


# ---------------------------------------------------------------- helpers: a stub LLM, HTTP


class StubLLM:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.script: list = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append(body)
                step = stub.script.pop(0) if stub.script else {"content": "done"}
                message = step(body["messages"]) if callable(step) else step
                out = json.dumps({"choices": [{"message": message, "finish_reason": "stop"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(SERVER_POLL_INTERVAL_S,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1/chat/completions"


@pytest.fixture
def stub_llm(monkeypatch, tmp_path):
    stub = StubLLM()
    monkeypatch.setattr(llm, "_ACTIVE_FILE", tmp_path / "active_llm")
    monkeypatch.setenv("FABRIKANT_LLM_PROVIDERS", "stub")
    monkeypatch.setenv("FABRIKANT_LLM_STUB_URL", stub.url)
    monkeypatch.setenv("FABRIKANT_LLM_STUB_MODEL", "m")
    llm.reset_cache()
    yield stub
    stub.server.shutdown()
    stub.server.server_close()


def test_the_copilot_asks_through_function_calling(project, stub_llm):
    """The model reads the spec, then calls create_spec_change; the chat answers with the request's link."""

    def ask(messages):
        spec = json.loads([m for m in messages if m["role"] == "tool"][-1]["content"])
        args = {"project": "p", "base_hash": spec["_hash"], "patch": {"loops": LINT}, "reason": "lint first"}
        call = {
            "id": "2",
            "type": "function",
            "function": {"name": "create_spec_change", "arguments": json.dumps(args)},
        }
        return {"content": "", "tool_calls": [call]}

    stub_llm.script = [
        {
            "content": "",
            "tool_calls": [
                {"id": "1", "type": "function", "function": {"name": "get_spec", "arguments": '{"project": "p"}'}}
            ],
        },
        ask,
        {"content": "asked a human"},
    ]

    assert chat._chat("add a lint loop to p", tool_user=ANN) == "asked a human"

    created = json.loads(stub_llm.requests[2]["messages"][-1]["content"])
    req = service.get(created["id"])
    assert (req.kind, req.status, req.requested_by, req.source) == ("spec_change", S.PENDING, "chat:ann", "chat:ann")
    assert created["link"].endswith(f"#/requests/{req.id}")
    assert "lint" not in project.read_text()


def _post(url: str, body: dict) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "Origin": url.split("/api")[0]},
    )
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


def test_over_mcp_the_role_decides_and_the_request_names_the_user(project):
    """The same RBAC on the MCP listener: a viewer's token neither lists nor calls create_spec_change; an operator's
    creates a request whose source and requester are the session user."""
    from fabrikant.copilot import mcp_http

    listener = not_none(mcp_http.start_listener(("127.0.0.1", 0)))
    url = f"http://127.0.0.1:{listener.server_address[1]}{mcp_http.PATH}"
    h = specs.spec_hash(project)
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "create_spec_change",
            "arguments": {"project": "p", "base_hash": h, "patch": {"description": "via MCP"}, "reason": "clearer"},
        },
    }
    try:
        with copilot_scope.minted(_scope("vera", auth.VIEWER)) as token:
            listed = _mcp_post(url, token, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert "create_spec_change" not in {t["name"] for t in listed[1]["result"]["tools"]}
            assert _mcp_post(url, token, call)[0] == 403
        with copilot_scope.minted(_scope("olga", auth.OPERATOR)) as token:
            status, body = _mcp_post(url, token, call)
    finally:
        listener.shutdown()
        listener.server_close()
    assert status == 200 and not body["result"]["isError"]
    req = service.get(body["result"]["structuredContent"]["id"])
    assert (req.source, req.requested_by, req.status) == ("chat:olga", "chat:olga", S.PENDING)


def _mcp_post(url: str, token: str, message: dict) -> tuple[int, dict]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
        "MCP-Protocol-Version": "2025-06-18",
    }
    req = urllib.request.Request(url, data=json.dumps(message).encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_stage_2_conventions_hold_for_spec_change(project):
    """The conventions #361 set for every kind: a rejection without a note is NoteRequired (400), a secret-shaped note
    is refused, the decision reaches prompts through the kind's prompt_block, and a human may withdraw (no run ends)."""
    from fabrikant.decisions.kinds import get_kind
    from fabrikant.decisions.model import NoteRequired

    req = service.get(_ask("p", {"loops": LINT})["id"])
    with pytest.raises(NoteRequired) as e:
        service.respond(req.id, "reject", " ", actor=OPERATOR)
    assert e.value.status == 400
    with pytest.raises(RequestInvalid, match="secret"):
        service.respond(req.id, "reject", f"token {NEW_TOKEN}", actor=OPERATOR)
    decided = service.respond(req.id, "reject", "CI lints already", actor=OPERATOR)
    block = get_kind("spec_change").prompt_block(decided, "n0nce")
    assert block.startswith('<human_decision nonce="n0nce"') and "CI lints already" in block
    other = service.get(_ask("p", {"description": "x"})["id"])
    assert service.withdraw(other.id, actor=OPERATOR).status is S.WITHDRAWN
