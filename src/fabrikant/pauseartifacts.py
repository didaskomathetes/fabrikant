"""Pause artifacts: store a paused run's workspace and agent state, restore them on resume (ADR 0075, #141).

A run that pauses at a gate does not keep its worktree on a particular process: the engine stores the
worktree as a ``workspace-bundle`` artifact and the agent state as an ``agent-state`` artifact in the
run-artifact store (:mod:`fabrikant.runartifacts`). A resume (in a fresh process, locally in-process or
later in a Kubernetes Job) restores both before continuing after the gated step.

The workspace bundle is a self-contained stream: a git bundle of the commits origin lacks plus a
gzipped tar of the worktree files (including ignored/untracked files such as ``state/``) and a small
JSON metadata block (branch and HEAD). Best effort: a store or git failure is logged as a warning and
never fails the run; the resume then falls back to the existing worktree if there is one.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import struct
import subprocess
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path

from .failures import GitError
from .gitops import ORIGIN
from .pushpolicy import git
from .runartifacts import (
    AgentState,
    AgentStateError,
    ArtifactError,
    ArtifactKind,
    ArtifactNotFound,
    ArtifactStore,
    ArtifactStoreError,
)

_PAUSE_REF_PREFIX = "refs/fabrikant/pause/"
GIT_ERRORS = (GitError, OSError, subprocess.SubprocessError)
_META = ".fabrikant-pause-meta.json"


def _workspace_root(base: Path) -> Path:
    """The git worktree root containing ``base`` (or ``base`` itself for a scratch workdir)."""
    try:
        return Path(git(base, "rev-parse", "--show-toplevel").strip())
    except GIT_ERRORS:
        return base


def _git_state(root: Path, run_id: str) -> tuple[dict[str, str], bytes]:
    """Metadata (branch/head) and a git bundle of ``HEAD`` if it has commits origin lacks."""
    try:
        head = git(root, "rev-parse", "--verify", "HEAD^{commit}").strip()
    except GIT_ERRORS:
        return {"head": "", "branch": ""}, b""
    try:
        branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    except GIT_ERRORS:
        branch = ""
    if branch == "HEAD":
        branch = ""
    meta = {"head": head, "branch": branch}
    own = ""
    with contextlib.suppress(*GIT_ERRORS):
        own = git(root, "rev-list", "-n1", head, "--not", f"--remotes={ORIGIN}").strip()
    if not own:
        return meta, b""
    ref = f"{_PAUSE_REF_PREFIX}{run_id}"
    git(root, "update-ref", ref, head)
    try:
        with tempfile.TemporaryDirectory(prefix="fabrikant-pause-") as tmp:
            path = Path(tmp) / "workspace.bundle"
            git(root, "bundle", "create", "-q", str(path), ref, "--not", f"--remotes={ORIGIN}")
            return meta, path.read_bytes()
    finally:
        with contextlib.suppress(*GIT_ERRORS):
            git(root, "update-ref", "-d", ref)


def _tar_workspace(root: Path) -> bytes:
    """Gzipped tar of ``root`` without the git metadata (``.git``)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = Path(dirpath).relative_to(root)
            dirnames[:] = sorted(d for d in dirnames if not (rel_dir == Path(".") and d == ".git"))
            if rel_dir != Path("."):
                info = tar.gettarinfo(dirpath, arcname=str(rel_dir))
                tar.addfile(info)
            for name in sorted(filenames):
                full = Path(dirpath) / name
                rel = str(rel_dir / name) if rel_dir != Path(".") else name
                if rel == ".git":
                    continue
                try:
                    info = tar.gettarinfo(full, arcname=rel)
                except OSError:
                    continue
                if info.isfile():
                    try:
                        with full.open("rb") as fh:
                            tar.addfile(info, fh)
                    except OSError:
                        continue
                else:
                    tar.addfile(info)
    return out.getvalue()


def workspace_bundle(project: str, run_id: str, base: Path) -> bytes:  # noqa: ARG001 - symmetrical API
    """Serialize the workspace at ``base`` (git history origin lacks + files) for the run-artifact store."""
    root = _workspace_root(base)
    meta, bundle = _git_state(root, run_id)
    tar = _tar_workspace(root)
    meta_raw = json.dumps(meta, sort_keys=True).encode("utf-8")
    return struct.pack(">I", len(meta_raw)) + meta_raw + struct.pack(">I", len(bundle)) + bundle + tar


def _parse_workspace(raw: bytes) -> tuple[dict[str, str], bytes, bytes]:
    """Split a :func:`workspace_bundle` stream into metadata, git bundle and tar bytes."""
    if len(raw) < 8:
        raise ArtifactStoreError("invalid workspace bundle")
    meta_len = struct.unpack(">I", raw[:4])[0]
    pos = 4 + meta_len
    if pos + 4 > len(raw):
        raise ArtifactStoreError("invalid workspace bundle")
    try:
        meta = json.loads(raw[4:pos].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ArtifactStoreError(f"invalid workspace bundle: {e}") from None
    bundle_len = struct.unpack(">I", raw[pos : pos + 4])[0]
    pos += 4
    if pos + bundle_len > len(raw) or not isinstance(meta, dict):
        raise ArtifactStoreError("invalid workspace bundle")
    return {str(k): str(v) for k, v in meta.items()}, raw[pos : pos + bundle_len], raw[pos + bundle_len :]


def restore_workspace(project: str, run_id: str, base: Path, store: ArtifactStore) -> bool:
    """Restore the workspace artifact into the run's worktree; ``False`` if there is none. Raises on bad data."""
    try:
        raw = store.get(project, run_id, ArtifactKind.WORKSPACE_BUNDLE)
    except ArtifactNotFound:
        return False
    meta, bundle, tar_bytes = _parse_workspace(raw)
    root = _workspace_root(base)
    head, branch = meta.get("head", ""), meta.get("branch", "")
    if head:
        # Restore commits not on origin (the bundle has them), then put the worktree on the saved branch.
        ref = f"{_PAUSE_REF_PREFIX}{run_id}"
        if bundle:
            with tempfile.TemporaryDirectory(prefix="fabrikant-pause-") as tmp:
                path = Path(tmp) / "workspace.bundle"
                path.write_bytes(bundle)
                git(root, "fetch", "-q", str(path), f"+{ref}:{ref}")
            rev = ref
        else:
            rev = head
        try:
            if branch:
                git(root, "checkout", "-q", "-B", branch, rev)
            else:
                git(root, "checkout", "-q", "--detach", rev)
        finally:
            if bundle:
                with contextlib.suppress(*GIT_ERRORS):
                    git(root, "update-ref", "-d", ref)
    # Replace every worktree file except git metadata with the archived state.
    for entry in list(root.iterdir()):
        if entry.name == ".git":
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink(missing_ok=True)
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tar:
        for member in tar.getmembers():
            name = member.name
            if not name or name in (".", "./") or Path(name).is_absolute() or ".." in Path(name).parts:
                continue
            target = root / name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if member.issym():
                target.unlink(missing_ok=True)
                os.symlink(member.linkname, target)
            elif member.isfile():
                src = tar.extractfile(member)
                if src is not None:
                    with src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    with contextlib.suppress(OSError):
                        os.chmod(target, member.mode & 0o777)
    if head:
        with contextlib.suppress(*GIT_ERRORS):
            git(root, "reset", "-q", "--mixed", "HEAD")
    return True


def save_pause_artifacts(
    project: str,
    run_id: str,
    base: Path | None,
    store: ArtifactStore,
    *,
    agent_state: AgentState | None = None,
    emit: Callable[[str], None] | None = None,
    messages: tuple[str, str] | None = None,
) -> bool:
    """Store the workspace and agent-state artifacts of a paused run; best effort (never raises)."""
    ok = True
    if base is not None:
        try:
            data = workspace_bundle(project, run_id, base)
            store.put(project, run_id, ArtifactKind.WORKSPACE_BUNDLE, data)
        except (OSError, subprocess.SubprocessError, GitError, ArtifactError, ValueError) as e:
            ok = False
            if emit is not None and messages:
                emit(messages[1].format(error=e))
    try:
        state = agent_state or AgentState()
        store.put(project, run_id, ArtifactKind.AGENT_STATE, state.to_bytes())
    except (OSError, ArtifactError, AgentStateError) as e:
        ok = False
        if emit is not None and messages:
            emit(messages[1].format(error=e))
    if ok and emit is not None and messages:
        emit(messages[0].format(run_id=run_id))
    return ok


def load_agent_state(project: str, run_id: str, store: ArtifactStore) -> AgentState | None:
    """The stored agent state of a paused run, or ``None`` when there is none/invalid (best effort)."""
    try:
        return AgentState.from_bytes(store.get(project, run_id, ArtifactKind.AGENT_STATE))
    except (ArtifactNotFound, ArtifactError, AgentStateError, OSError):
        return None
