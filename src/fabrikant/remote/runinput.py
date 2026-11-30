"""Run input: everything a remote run needs, packed on the server and unpacked in the run pod.

The archive holds the run request, the expanded spec reduced to the one loop, the spec-relative
files that loop references (prompt files, ``scripts/...``) and a git bundle of origin's default branch,
the target branch and the branches the loop names.
The pod therefore needs no access to the server's filesystem and no credentials to start working.
"""

from __future__ import annotations

import copy
import json
import subprocess
import tarfile
import tempfile
import urllib.parse
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .. import config, gitops, spec_sources
from ..hosting.base import GITHUB_HOST, repo_host
from ..launcher.request import RunRequest
from .branches import loop_branches

REQUEST_NAME = "request.json"
SPEC_NAME = "spec.json"
REPO_NAME = "repo.json"
BUNDLE_NAME = "repo.bundle"
FILES_DIR = "files"
PROMPTS_DIR = "prompts-input"
_PROMPT_KEY = "prompt_file"
# git takes the GitHub token from the pod's environment through gh (the run image has no credential helper).
_GITHUB_CREDENTIAL_KEY = f"credential.https://{GITHUB_HOST}.helper"
_GITHUB_CREDENTIAL_HELPER = "!gh auth git-credential"
# Spec keys that point to files or settings of the server's machine.
_SERVER_ONLY_KEYS = (gitops.SPEC_ENV_FILE_KEY, "vars", "relay", "_path", "_error")


@dataclass(frozen=True)
class RepoInfo:
    """Repository of the run, as the pod sets it up."""

    branch: str
    default_branch: str = ""  # of origin; `origin/HEAD` in the pod
    base: str = ""  # commit of the branch in the bundle
    push_url: str = ""  # the server repository's origin, without credentials
    user_name: str = ""
    user_email: str = ""


def strip_url_credentials(url: str) -> str:
    """``https://user:token@host/x`` → ``https://host/x``; other forms unchanged."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or "@" not in parts.netloc:
        return url
    return urllib.parse.urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))


def _git(cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=300, check=False)
    if p.returncode != 0:
        raise gitops.GitError(f"git {args[0]} failed: {p.stderr.strip()}", p.stderr)
    return p.stdout.strip()


def _git_setting(cwd: Path, *args: str) -> str:
    """Output of a git query that may find nothing (``""``)."""
    try:
        return _git(cwd, *args)
    except gitops.GitError:
        return ""


def _strings(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _strings(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _strings(value)


def _referenced_files(spec: dict, loop: dict, spec_path: str) -> dict[str, Path]:
    """``{path in the pod, relative to the spec: file here}``; rewrites ``prompt_file`` values in ``loop``."""
    files: dict[str, Path] = {}
    for index, step in enumerate(loop["steps"]):
        raw = step.get(_PROMPT_KEY)
        if not isinstance(raw, str):
            continue
        source = spec_sources.resolve_relative(raw, spec_path)
        if source.is_file() and not source.resolve().is_relative_to(config.PACKAGE_DIR):
            step[_PROMPT_KEY] = f"{PROMPTS_DIR}/{index}-{source.name}"
            files[step[_PROMPT_KEY]] = source
    for text in _strings([loop, spec.get("env")]):
        for rel in spec_sources.script_references(text):
            source = spec_sources.resolve_relative(rel, spec_path)
            if source.is_file() and not source.resolve().is_relative_to(config.PACKAGE_DIR):
                files[rel] = source
    return files


def pack(spec: dict, request: RunRequest, dest: Path) -> None:
    """Write the input archive of ``request`` to ``dest`` (fetches the spec's repository first)."""
    loop = copy.deepcopy(spec["loops"][request.loop])
    shipped = {k: v for k, v in spec.items() if k not in _SERVER_ONLY_KEYS}
    shipped["loops"] = {request.loop: loop}
    files = _referenced_files(spec, loop, spec.get("_path", ""))
    repo = spec.get("repo")
    with tempfile.TemporaryDirectory(prefix="fabrikant-input-") as tmp:
        staging = Path(tmp)
        documents: dict[str, Any] = {REQUEST_NAME: request.to_dict(), SPEC_NAME: shipped}
        bundle = staging / BUNDLE_NAME
        if repo:
            root = Path(spec["root"])
            named = loop_branches(spec, request.loop, request).named
            bundled = gitops.bundle_origin(root, repo["branch"], named, bundle)
            documents[REPO_NAME] = asdict(
                RepoInfo(
                    branch=repo["branch"],
                    default_branch=bundled.default_branch,
                    base=_git(root, "rev-parse", bundled.ref),
                    push_url=strip_url_credentials(_git_setting(root, "remote", "get-url", "origin")),
                    user_name=_git_setting(root, "config", "user.name"),
                    user_email=_git_setting(root, "config", "user.email"),
                )
            )
        with tarfile.open(dest, "w:gz") as tar:
            for name, document in documents.items():
                path = staging / name
                path.write_text(json.dumps(document, default=str), encoding="utf-8")
                tar.add(path, arcname=name)
            if repo:
                tar.add(bundle, arcname=BUNDLE_NAME)
            for rel, source in sorted(files.items()):
                tar.add(source.resolve(), arcname=f"{FILES_DIR}/{rel}")


def _checkout(info: RepoInfo, bundle: Path, mirror: Path, root: Path) -> None:
    """Local mirror of the bundled branches as ``origin`` (the run fetches offline), real remote for pushes."""
    mirror.mkdir(parents=True)
    _git(mirror, "init", "-q", "--bare")
    _git(mirror, "fetch", "-q", str(bundle), "refs/remotes/origin/*:refs/heads/*")
    _git(mirror, "symbolic-ref", "HEAD", f"refs/heads/{info.default_branch or info.branch}")
    root.parent.mkdir(parents=True, exist_ok=True)
    _git(root.parent, "clone", "-q", "--branch", info.branch, str(mirror), str(root))
    if info.push_url:
        _git(root, "remote", "set-url", "--push", "origin", info.push_url)
        if info.push_url.startswith("https://") and repo_host(info.push_url) == GITHUB_HOST:
            _git(root, "config", _GITHUB_CREDENTIAL_KEY, _GITHUB_CREDENTIAL_HELPER)
    for key, value in (("user.name", info.user_name), ("user.email", info.user_email)):
        _git(root, "config", key, value or ("fabrikant" if key == "user.name" else "fabrikant@localhost"))


@dataclass(frozen=True)
class UnpackedRun:
    """An input archive set up below a fresh fabrikant home."""

    request: RunRequest
    repo: RepoInfo | None


def unpack(archive: Path, home: Path) -> UnpackedRun:
    """Set up spec, files and repository of ``archive`` below ``home`` (``<home>/projects`` is searched)."""
    staging = home / "input"
    staging.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(staging, filter="data")
    request = RunRequest.from_dict(json.loads((staging / REQUEST_NAME).read_text(encoding="utf-8")))
    spec = json.loads((staging / SPEC_NAME).read_text(encoding="utf-8"))
    name = str(spec["name"])
    root = home / "repos" / name
    repo = None
    if (staging / REPO_NAME).is_file():
        repo = RepoInfo(**json.loads((staging / REPO_NAME).read_text(encoding="utf-8")))
        _checkout(repo, staging / BUNDLE_NAME, home / "mirrors" / f"{name}.git", root)
    else:
        root.mkdir(parents=True, exist_ok=True)  # without `repo:` the loop starts in an empty directory
    spec["root"] = str(root)
    projects = home / "projects"
    projects.mkdir(parents=True, exist_ok=True)
    if (staging / FILES_DIR).is_dir():
        for source in (staging / FILES_DIR).rglob("*"):
            if source.is_file():
                target = projects / source.relative_to(staging / FILES_DIR)
                target.parent.mkdir(parents=True, exist_ok=True)
                source.replace(target)
    (projects / f"{name}.fabrikant.json").write_text(json.dumps(spec), encoding="utf-8")
    return UnpackedRun(request, repo)
