"""What goes into a remote run and what it publishes: input archive, code result, scrubbing, relay (ADR 0073)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest
from helpers import put_run

from fabrikant import config, connections, sandbox, secrets
from fabrikant.launcher import RunRequest
from fabrikant.remote import branches, publisher, relay, relay_client, runinput, support
from fabrikant.remote.delivery import DirectoryDelivery, FileChunk, PartKind
from fabrikant.remote.paths import IoPaths

SECRET = "hunter2-hunter2-hunter2"


@pytest.fixture
def known_secret(monkeypatch):
    monkeypatch.setattr(secrets, "_runtime_secrets", [SECRET])


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def _repo(path: Path) -> str:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "user.email", "t@example.com")
    (path / "a.txt").write_text("a\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return _git(path, "rev-parse", "HEAD")


def test_scrub_masks_known_values_and_token_formats_but_not_code(known_secret):
    text = f"v={SECRET} gh=ghp_{'a' * 30} url=https://u:pw12345@h key = settings['key']"
    out = secrets.scrub({"x": [text, 3]})["x"][0]
    assert SECRET not in out and "ghp_" not in out and "pw12345" not in out
    assert "key = settings['key']" in out


def test_result_bundle_contains_commits_and_uncommitted_changes(tmp_path):
    repo = tmp_path / "repo"
    base = _repo(repo)
    warnings: list[str] = []
    assert publisher.result_bundle(repo, base, "r1", warnings.append) is None, "nothing changed"
    (repo / "new.txt").write_text("new\n")
    bundle = publisher.result_bundle(repo, base, "r1", warnings.append)
    assert bundle is not None and not warnings
    (tmp_path / "r.bundle").write_bytes(bundle)
    assert "refs/fabrikant/runs/r1" in _git(repo, "bundle", "list-heads", str(tmp_path / "r.bundle"))


def test_result_bundle_with_a_secret_in_any_commit_is_withheld(tmp_path, known_secret):
    repo = tmp_path / "repo"
    base = _repo(repo)
    (repo / "leak").write_text(SECRET)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add")
    (repo / "leak").unlink()  # removed again: still in the history
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "remove")
    warnings: list[str] = []
    assert publisher.result_bundle(repo, base, "r1", warnings.append) is None
    assert "secret" in warnings[0]


def test_result_bundle_ignores_secret_looking_lines_that_a_commit_removes(tmp_path):
    repo = tmp_path / "repo"
    (repo / "x").parent.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.com")
    (repo / "README.md").write_text("example: postgresql://user:pw@host/db\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("generated\n")
    warnings: list[str] = []
    assert publisher.result_bundle(repo, base, "r1", warnings.append) is not None and not warnings


def test_publisher_sends_only_what_changed_and_scrubs_files(tmp_path, runs_dir, known_secret):
    outbox = DirectoryDelivery(tmp_path / "out")
    pub = publisher.RunPublisher(outbox, "demo", "r1")
    pub.publish()
    assert outbox.fetch(0).parts == ()
    directory = config.RUNS_DIR / "demo"
    directory.mkdir(parents=True)
    (directory / "r1.log").write_text(f"line {SECRET}\nhalf")
    pub.publish()
    pub.publish()
    parts = outbox.fetch(0).parts
    assert [json.loads(p.data)["text"] for p in parts] == ["line [REDACTED]\n"]
    pub.publish(final=True)
    assert json.loads(outbox.fetch(1).parts[0].data) == {"offset": len("line [REDACTED]\n"), "text": "half"}

    (directory / "r1-x.prompt.md").write_text(SECRET)
    (directory / "r1-binary").write_bytes(b"\xff\xfe")
    (directory / "r1.json").write_text("{}")
    warnings: list[str] = []
    pub.publish_run_files(warnings.append)
    chunks = [FileChunk.decode(p.data) for p in outbox.fetch(2).parts if p.kind is PartKind.FILE]
    assert [(c.name, c.data) for c in chunks] == [("r1-x.prompt.md", b"[REDACTED]")]
    assert "r1-binary" in warnings[0]


def test_an_oversized_record_loses_output_not_the_run(monkeypatch):
    monkeypatch.setattr(publisher, "MAX_PART_BYTES", 10_000)
    record = {"id": "r", "steps": [{"output": "a" * 20_000 + "END"}, {"output": "short"}, {}]}
    steps = json.loads(publisher._record_json(record))["steps"]
    assert len(steps[0]["output"]) < 5000 and steps[0]["output"].endswith("END")
    assert steps[1]["output"] == "short"


def test_split_and_batches():
    assert publisher._split_lines("a\nbb\ncc\n", 4) == ["a\n", "bb\n", "cc\n"]
    assert publisher._split_lines("abcdef", 4) == ["abcd", "ef"]
    assert publisher._split_lines("", 4) == []
    assert len(publisher._batches([{"a": "x" * 10}] * 3, 25)) == 3


def test_input_archive_round_trip(tmp_path, projects_dir):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    root = tmp_path / "root"
    base = _repo(root)
    _git(root, "remote", "add", "origin", str(origin))
    _git(root, "push", "-q", "origin", "main")
    (projects_dir / "scripts").mkdir()
    (projects_dir / "scripts" / "run.sh").write_text("true\n")
    (projects_dir / "p.md").write_text("prompt\n")
    spec = {
        "name": "demo",
        "root": str(root),
        "repo": {"branch": "main"},
        "_path": str(projects_dir / "demo.fabrikant.yaml"),
        "github_env_file": "/home/someone/tokens.env",
        "vars": {"a": "b"},
        "loops": {
            "one": {
                "steps": [
                    {"type": "agent", "prompt_file": "p.md"},
                    {"type": "shell", "cmd": "sh scripts/run.sh ./scripts/../x scripts/missing.sh"},
                ]
            },
            "other": {"steps": []},
        },
    }
    archive = tmp_path / "input.tar.gz"
    runinput.pack(spec, RunRequest("demo", "one", run_id="r1"), archive)
    assert spec["loops"]["one"]["steps"][0]["prompt_file"] == "p.md", "the server's spec is not changed"

    unpacked = runinput.unpack(archive, tmp_path / "home")

    assert unpacked.request.run_id == "r1"
    assert unpacked.repo is not None and unpacked.repo.base == base
    shipped = json.loads((tmp_path / "home" / "projects" / "demo.fabrikant.json").read_text())
    assert list(shipped["loops"]) == ["one"]
    assert "github_env_file" not in shipped and "vars" not in shipped
    assert (tmp_path / "home" / "projects" / shipped["loops"]["one"]["steps"][0]["prompt_file"]).read_text()
    assert (tmp_path / "home" / "projects" / "scripts" / "run.sh").is_file()
    checkout = Path(shipped["root"])
    assert _git(checkout, "rev-parse", "origin/main") == base
    assert _git(checkout, "remote", "get-url", "--push", "origin") == str(origin)


def test_input_without_repository_starts_empty(tmp_path, projects_dir):
    spec = {"name": "demo", "root": str(tmp_path), "loops": {"one": {"steps": [{"type": "shell", "cmd": "true"}]}}}
    archive = tmp_path / "input.tar.gz"
    runinput.pack(spec, RunRequest("demo", "one"), archive)
    with tarfile.open(archive) as tar:
        assert sorted(tar.getnames()) == ["request.json", "spec.json"]
    assert runinput.unpack(archive, tmp_path / "home").repo is None
    assert list((tmp_path / "home" / "repos" / "demo").iterdir()) == []


def test_resume_input_carries_record_log_and_bundle(tmp_path, projects_dir, monkeypatch):
    """ADR 0073 §6 (#302): the resume dispatch ships the parked run's record, log and the
    delivered worktree bundle; unpack seeds the pod's store and points the mirror's loop
    branch at the bundle tip, so the pod continues the run from the delivered work."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    root = tmp_path / "root"
    base = _repo(root)
    _git(root, "remote", "add", "origin", str(origin))
    _git(root, "push", "-q", "origin", "main")
    spec = {"name": "demo", "root": str(root), "repo": {"branch": "main"}, "loops": {"one": {"steps": []}}}

    # The parked run's delivered worktree state: one commit on top of base, packed as the
    # result bundle of the run (refs/fabrikant/runs/r-1).
    (root / "work.txt").write_text("run work\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "run work")
    _git(root, "update-ref", "refs/fabrikant/runs/r-1", "HEAD")
    run_dir = tmp_path / "runs" / "demo"
    run_dir.mkdir(parents=True)
    bundle = run_dir / "r-1.bundle"
    _git(root, "bundle", "create", str(bundle), "refs/fabrikant/runs/r-1", f"^{base}")
    tip = _git(root, "rev-parse", "HEAD")
    (run_dir / "r-1.log").write_text("[00:00:00] work done\n")
    monkeypatch.setenv(config.RUN_STORE_ENV, config.RUN_STORE_JSON)  # the pod's throw-away store
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path / "runs")
    put_run(
        "demo",
        {"id": "r-1", "project": "demo", "loop": "one", "status": "needs_approval", "started": "1", "steps": []},
    )
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path / "runs")

    archive = tmp_path / "input.tar.gz"
    runinput.pack(spec, RunRequest("demo", "one", run_id="r-1", resume_id="r-1", resume_bundle=True), archive)
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert runinput.RUN_NAME in names and runinput.RUN_LOG_NAME in names and runinput.RESUME_BUNDLE_NAME in names

    runinput.unpack(archive, tmp_path / "home")
    checkout = tmp_path / "home" / "repos" / "demo"
    assert _git(checkout, "rev-parse", "origin/main") == tip, "the mirror's loop branch continues at the bundle tip"
    record = json.loads((tmp_path / "runs" / "demo" / "r-1.json").read_text())
    assert record["status"] == "needs_approval"
    assert (tmp_path / "runs" / "demo" / "r-1.log").read_text().startswith("[00:00:00]")


def test_resume_pack_refuses_a_run_that_is_not_parked(tmp_path, projects_dir, monkeypatch):
    spec = {"name": "demo", "root": str(tmp_path), "loops": {"one": {"steps": []}}}
    put_run("demo", {"id": "r-1", "project": "demo", "loop": "one", "status": "pass", "started": "1", "steps": []})
    with pytest.raises(ValueError, match="parked|Freigabe"):
        runinput.pack(
            spec, RunRequest("demo", "one", run_id="r-1", resume_id="r-1", resume_bundle=True), tmp_path / "in.tar.gz"
        )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://x-access-token:abc@github.com/o/r.git", "https://github.com/o/r.git"),
        ("https://github.com/o/r", "https://github.com/o/r"),
        ("git@github.com:o/r.git", "git@github.com:o/r.git"),
    ],
)
def test_remote_url_loses_credentials(url, expected):
    assert runinput.strip_url_credentials(url) == expected


@pytest.mark.parametrize(
    ("loop", "extra", "count"),
    [
        ({"steps": [{"type": "shell"}]}, {}, 0),
        ({"tier": 2, "steps": [{"type": "shell"}]}, {}, 0),  # parks remotely, resumes from the bundle (ADR 0073 §6)
        ({"steps": [{"type": "shell", "approval_when": {"a": "b"}}]}, {}, 0),
        ({"steps": [{"type": "human_gate"}, {"type": "state"}, {"type": "alert_route"}]}, {}, 2),
        ({"steps": [{"type": "agent", "connection": "x"}]}, {}, 1),
        ({"steps": [{"type": "shell"}]}, {"relay": {}}, 0),
        ({"steps": [{"type": "shell"}]}, {"relay": {"tasks": []}}, 1),
    ],
)
def test_unsupported_features_are_named(loop, extra, count):
    spec = {"loops": {"l": loop}, **extra}
    assert len(support.unsupported_reasons(spec, "l", RunRequest("p", "l"))) == count


def test_resume_and_default_connection_are_unsupported(monkeypatch):
    spec = {"loops": {"l": {"steps": [{"type": "agent"}]}}}
    assert support.unsupported_reasons(spec, "l", RunRequest("p", "l", resume_id="x"))
    monkeypatch.setattr(connections, "default_connection", lambda *a, **k: object())
    assert support.unsupported_reasons(spec, "l", RunRequest("p", "l"))


def test_relay_replaces_docker_run_and_stop(tmp_path, monkeypatch):
    paths = IoPaths(tmp_path / "io")
    monkeypatch.setenv("FABRIKANT_IO_DIR", str(paths.root))
    monkeypatch.setenv("FABRIKANT_SANDBOX", "1")
    monkeypatch.setenv("FABRIKANT_SANDBOX_RUNTIME", "relay")
    monkeypatch.setenv("FABRIKANT_EGRESS_PROXY_URL", "http://10.0.0.1:8888")
    helpers = tmp_path / "helpers"
    helpers.mkdir()
    (helpers / "tool.py").write_text("print()\n")
    exchange = sandbox.Exchange(tmp_path, "base", "refs/fabrikant/sandbox/s1")
    exchange.in_bundle.write_bytes(b"bundle")
    cfg = sandbox.SandboxConfig.from_env()
    cfg.helper_scripts = (str(helpers),)

    argv = sandbox.render_sandbox_cmd(
        cfg, "s1", ["sh", "-c", f"python3 {helpers}/tool.py"], exchange, {"HOME": "/root", "API_KEY": "k"}
    )

    directory = paths.sandbox / "fabrikant-agent-s1"
    assert argv[:2] == [sys.executable, "-I"] and argv[3] == str(directory)
    assert json.loads(argv[-1]) == {str(helpers): f"{relay.HELPERS_DIR}/0/helpers"}
    request = relay.SandboxRequest.from_json((directory / "request.json").read_text())
    assert request.env["API_KEY"] == "k" and request.env["HOME"] == "/home/agent"
    assert request.env["HTTPS_PROXY"] == "http://10.0.0.1:8888"
    assert request.command[-1] == f"python3 {relay.HELPERS_DIR}/0/helpers/tool.py" and request.has_helpers
    assert sandbox.relay_active()

    sandbox.stop_container("s1")
    assert (directory / "cancel").is_file()
    assert [p.name for p in directory.iterdir()] == ["cancel"], "no credentials or repository copy stay behind"
    assert relay.pending_requests(paths)[0].cancelled
    sandbox.stop_container("unknown")  # idempotent
    with pytest.raises(ValueError, match="invalid"):
        relay.request_dir(paths, "../x")


def test_helpers_named_only_in_prompt_or_environment_are_shipped(tmp_path):
    helpers = tmp_path / "scripts"
    helpers.mkdir()
    (helpers / "status.py").write_text("print()\n")
    (tmp_path / "in.bundle").write_bytes(b"bundle")
    argv = relay.render_relay_cmd(
        "s2",
        ["agent"],
        "ref",
        tmp_path / "in.bundle",
        tmp_path,
        {"TOOLS": f"{helpers}/status.py"},
        helpers=(str(helpers),),
        paths=IoPaths(tmp_path / "io"),
    )
    directory = tmp_path / "io" / "sandbox" / "s2"
    request = relay.SandboxRequest.from_json((directory / "request.json").read_text())
    moved = f"{relay.HELPERS_DIR}/0/scripts/status.py"
    assert request.has_helpers and request.env["TOOLS"] == moved
    (directory / "response").mkdir()
    (directory / "response" / "exit").write_text("0\n")
    prompt = io.BytesIO(f"run {helpers}/status.py".encode())
    relay_client.relay(directory, tmp_path, prompt, io.BytesIO(), io.BytesIO(), json.loads(argv[-1]))
    assert (directory / "stdin").read_text() == f"run {moved}"


def test_input_holds_default_target_and_named_branches_only(tmp_path):
    origin, root, other = tmp_path / "origin.git", tmp_path / "root", tmp_path / "other"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    _repo(other)
    _git(other, "remote", "add", "origin", str(origin))
    _git(other, "push", "-q", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(origin), str(root)], check=True, capture_output=True)
    for branch in ("release", "feat/issue-5", "feat/unrelated"):
        _git(other, "checkout", "-q", "-b", branch, "main")
        (other / "work.txt").write_text(f"{branch}\n")
        _git(other, "add", "-A")
        _git(other, "commit", "-q", "-m", "work")
        _git(other, "push", "-q", "origin", branch)
    steps = [
        {"type": "git", "name": "prepare", "branch": "feat/issue-{issue_number}"},
        {"type": "git", "name": "new", "branch": "feat/not-yet-there"},
        {"type": "pr", "name": "pr", "base": "main"},
    ]
    spec = {"name": "demo", "root": str(root), "repo": {"branch": "release"}, "loops": {"l": {"steps": steps}}}
    request = RunRequest("demo", "l", run_id="r", initial_vars={"issue_number": "5"})

    runinput.pack(spec, request, tmp_path / "input.tar.gz")
    runinput.unpack(tmp_path / "input.tar.gz", tmp_path / "home")

    pod = tmp_path / "home" / "repos" / "demo"
    remote = _git(pod, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes/origin").split()
    assert sorted(remote) == ["HEAD", "feat/issue-5", "main", "release"]
    assert _git(pod, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/main"
    assert _git(pod, "rev-parse", "--abbrev-ref", "HEAD") == "release"
    assert _git(pod, "show", "origin/feat/issue-5:work.txt") == "feat/issue-5"


def test_branch_names_unknown_at_the_start_are_refused():
    steps = [
        {"type": "git", "name": "prepare", "branch": "{prefix}/{picked}"},
        {"type": "git", "name": "odd", "branch": "a b"},
        {"type": "git", "name": "run", "branch": "tmp/{run_id}"},
    ]
    spec = {"repo": {"branch": "main"}, "env": {"prefix": "x"}, "loops": {"l": {"steps": steps}}}
    request = RunRequest("p", "l", run_id="r1")
    found = branches.loop_branches(spec, "l", request)
    assert found.named == ("tmp/r1",), "an invalid name never reaches git"
    assert found.unresolved == (branches.UnresolvedBranch("prepare", ("picked",)),)
    [reason] = support.unsupported_reasons(spec, "l", request)
    assert "picked" in reason and "prepare" in reason
    assert not support.unsupported_reasons({**spec, "repo": None}, "l", request)


def test_relay_client_mirrors_the_response(tmp_path):
    directory, out_dir = tmp_path / "request", tmp_path / "out"
    (directory / "response").mkdir(parents=True)
    out_dir.mkdir()
    out, err = io.BytesIO(), io.BytesIO()
    codes: list[int] = []
    thread = threading.Thread(
        target=lambda: codes.append(relay_client.relay(directory, out_dir, io.BytesIO(b"prompt"), out, err))
    )
    thread.start()
    response = directory / "response"
    deadline = time.monotonic() + 10
    while not (directory / "ready").exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    (response / "stdout").write_bytes(b"hel")
    (response / "exit").write_text("")  # still being written: not finished
    time.sleep(0.5)
    assert thread.is_alive()
    with (response / "stdout").open("ab") as f:
        f.write(b"lo")
    (response / "stderr").write_bytes(b"warn")
    (response / "result.bundle").write_bytes(b"B")
    (response / "exit").write_text("3\n")
    thread.join(10)
    assert codes == [3]
    assert (out.getvalue(), err.getvalue()) == (b"hello", b"warn")
    assert (directory / "stdin").read_bytes() == b"prompt"
    assert (out_dir / "result.bundle").read_bytes() == b"B"


def test_relay_client_cancelled(tmp_path):
    (tmp_path / "response").mkdir()
    (tmp_path / "cancel").touch()
    code = relay_client.relay(tmp_path, tmp_path, io.BytesIO(), io.BytesIO(), io.BytesIO())
    assert code == relay_client.EXIT_CANCELLED


@pytest.mark.parametrize(
    ("push_url", "helper"),
    [
        ("https://github.com/o/r", "!gh auth git-credential"),
        ("https://gitlab.com/o/r", ""),
        ("git@github.com:o/r.git", ""),
    ],
)
def test_pod_checkout_pushes_to_github_with_the_token_through_gh(tmp_path, push_url, helper):
    source = tmp_path / "source"
    _repo(source)
    _git(source, "update-ref", "refs/remotes/origin/main", "HEAD")
    bundle = tmp_path / "repo.bundle"
    _git(source, "bundle", "create", str(bundle), "refs/remotes/origin/main")
    root = tmp_path / "pod" / "root"

    runinput._checkout(runinput.RepoInfo(branch="main", push_url=push_url), bundle, tmp_path / "mirror.git", root)

    found = subprocess.run(
        ["git", "-C", str(root), "config", "--local", "--get", "credential.https://github.com.helper"],
        capture_output=True,
        text=True,
    )
    assert found.stdout.strip() == helper
