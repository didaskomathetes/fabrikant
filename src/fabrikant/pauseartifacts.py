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
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import tarfile
import tempfile
import zlib
from collections.abc import Callable, Mapping
from pathlib import Path

from . import checkpoint
from .failures import GitError
from .gitops import ORIGIN, _git_fetch, repo_lock, run_worktree_path, sync_tracking_ref
from .i18n import t
from .observability import Level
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
_BRANCH_BACKUP_REF_PREFIX = "refs/fabrikant/branch-backup/"
GIT_ERRORS = (GitError, OSError, subprocess.SubprocessError)
_META = ".fabrikant-pause-meta.json"

#: Run-record fields of a paused run's artifacts: the store and the digests of the workspace bundle and
#: agent state (""/missing: a run paused before these fields existed — best effort restore without verification).
STORE_FIELD = "pause_store"
DIGEST_FIELD = "pause_digest"
AGENT_DIGEST_FIELD = "agent_state_digest"

#: The run-record fields naming/locating a paused run's artifacts (cleared once they are deleted).
ARTIFACT_FIELDS = (STORE_FIELD, DIGEST_FIELD, AGENT_DIGEST_FIELD)

#: Artifact kinds stored for a paused run.
PAUSE_ARTIFACT_KINDS = (ArtifactKind.WORKSPACE_BUNDLE, ArtifactKind.AGENT_STATE)


class WorkspaceReconcileError(RuntimeError):
    """A pushed commit cannot be reconciled with the run's workspace (e.g. the trees differ): stop the resume."""


def _digest(data: bytes) -> str:
    """SHA-256 hex digest of an artifact's bytes."""
    return hashlib.sha256(data).hexdigest()


def checkpoint_strings(ctx: Mapping[str, object]) -> tuple[str, ...]:
    """Engine-only checkpoint context variables as ``key=value`` strings for :class:`AgentState.checkpoints`."""
    return tuple(
        f"{key}={ctx[key]}" for key in sorted(checkpoint.ENGINE_ONLY_VARS) if key in ctx and str(ctx[key] or "")
    )


def checkpoint_vars(values: tuple[str, ...] | list[str]) -> dict[str, str]:
    """Parse :func:`checkpoint_strings` back into engine-only checkpoint context variables (unknown keys dropped)."""
    out: dict[str, str] = {}
    for item in values:
        key, sep, value = str(item).partition("=")
        if sep and key in checkpoint.ENGINE_ONLY_VARS and value:
            out[key] = value
    return out


def _workspace_root(project: str, run_id: str, base: Path) -> Path:
    """The run's explicit workspace root containing ``base`` (or ``base`` itself for a scratch workdir).

    Never snapshots an enclosing source checkout: only the run's own worktree (whose ``.git`` is a linked-worktree
    file) or ``base`` itself counts."""
    worktree = run_worktree_path(project, run_id)
    if base == worktree or worktree in base.parents:
        return worktree
    try:
        resolved_base, resolved_worktree = base.resolve(), worktree.resolve()
    except OSError:
        resolved_base, resolved_worktree = base, worktree
    if resolved_base == resolved_worktree or resolved_worktree in resolved_base.parents:
        return worktree
    try:
        top = Path(git(base, "rev-parse", "--show-toplevel").strip())
    except GIT_ERRORS:
        return base
    return top if (top / ".git").is_file() else base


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
    head = _saved_head(root, branch, head)  # a same-tree re-commit of the published head yields to it (#850)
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
            keep: list[str] = []
            for name in sorted(dirnames):
                if rel_dir == Path(".") and name == ".git":
                    continue
                full = Path(dirpath) / name
                rel = str(rel_dir / name) if rel_dir != Path(".") else name
                if full.is_symlink():
                    # os.walk does not descend into symlinked directories; archive the link itself.
                    try:
                        tar.addfile(tar.gettarinfo(full, arcname=rel))
                    except OSError:
                        continue
                else:
                    keep.append(name)
            dirnames[:] = keep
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


def workspace_bundle(project: str, run_id: str, base: Path) -> bytes:
    """Serialize the workspace at ``base`` (git history origin lacks + files) for the run-artifact store."""
    root = _workspace_root(project, run_id, base)
    meta, bundle = _git_state(root, run_id)
    tar = _tar_workspace(root)
    meta_raw = json.dumps(meta, sort_keys=True).encode("utf-8")
    return struct.pack(">I", len(meta_raw)) + meta_raw + struct.pack(">I", len(bundle)) + bundle + tar


def _parse_workspace(raw: bytes) -> tuple[dict[str, str], bytes, bytes]:
    """Split a :func:`workspace_bundle` stream into metadata, git bundle and tar bytes."""
    if len(raw) < 8:
        raise ArtifactStoreError(t("pauseartifacts.workspace_invalid"))
    meta_len = struct.unpack(">I", raw[:4])[0]
    pos = 4 + meta_len
    if pos + 4 > len(raw):
        raise ArtifactStoreError(t("pauseartifacts.workspace_invalid"))
    try:
        meta = json.loads(raw[4:pos].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ArtifactStoreError(t("pauseartifacts.workspace_invalid_detail", error=e)) from None
    bundle_len = struct.unpack(">I", raw[pos : pos + 4])[0]
    pos += 4
    if pos + bundle_len > len(raw) or not isinstance(meta, dict):
        raise ArtifactStoreError(t("pauseartifacts.workspace_invalid"))
    return {str(k): str(v) for k, v in meta.items()}, raw[pos : pos + bundle_len], raw[pos + bundle_len :]


def _extract_workspace(tar_bytes: bytes, dest: Path) -> None:
    """Extract a workspace tar into ``dest``, refusing unsafe names and wrapping corrupt archives."""
    dest_root = dest.resolve()
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tar:
            for member in tar.getmembers():
                name = member.name
                if (
                    not name
                    or name in (".", "./")
                    or name == ".git"
                    or name.startswith(".git/")
                    or Path(name).is_absolute()
                    or ".." in Path(name).parts
                ):
                    continue
                target = dest / name
                parent = target.parent
                parent.mkdir(parents=True, exist_ok=True)
                resolved_parent = parent.resolve()
                if resolved_parent != dest_root and dest_root not in resolved_parent.parents:
                    raise ArtifactStoreError(t("pauseartifacts.workspace_path_escape"))
                if member.isdir():
                    if target.is_symlink() or (target.exists() and not target.is_dir()):
                        target.unlink()
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if target.is_symlink() or target.is_file():
                    target.unlink()
                elif target.is_dir():
                    shutil.rmtree(target)
                if member.issym():
                    os.symlink(member.linkname, target)
                elif member.isfile():
                    src = tar.extractfile(member)
                    if src is not None:
                        with src, target.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        with contextlib.suppress(OSError):
                            os.chmod(target, member.mode & 0o777)
    except ArtifactStoreError:
        raise
    except (tarfile.TarError, OSError, EOFError, ValueError, zlib.error) as e:
        raise ArtifactStoreError(t("pauseartifacts.workspace_invalid_detail", error=e)) from e


def _reattach_branch(
    root: Path,
    run_id: str,
    branch: str,
    rev: str,
    emit: Callable[[str, Level], None] | None,
) -> None:
    """Detach ``root`` at ``rev`` and re-attach ``branch`` there when it is free; stay detached on failure.

    The shared repository lock covers the checkout and branch/ref updates (#460). A displaced local branch tip is
    kept under a backup ref before the branch is rewound; a newly created backup is removed again when
    ``branch -f`` fails, while a backup that existed before is kept. ``emit`` gets the failure warning at
    ``Level.WARNING``."""
    with repo_lock(root):
        git(root, "checkout", "-q", "--detach", rev)
        if not branch:
            return
        backup = ""
        backup_existed = False
        moved = False
        try:
            target = git(root, "rev-parse", "--verify", f"{rev}^{{commit}}").strip()
            tip = git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", ok_codes=(0, 1)).strip()
            if tip and tip != target:
                # Keep a displaced tip (e.g. commits another run made on the released branch) under a backup ref
                # before `branch -f` rewinds the local branch to the saved commit.
                backup = f"{_BRANCH_BACKUP_REF_PREFIX}{run_id}/{tip}"
                backup_existed = bool(git(root, "rev-parse", "--verify", "--quiet", backup, ok_codes=(0, 1)).strip())
                git(root, "update-ref", backup, tip)
            git(root, "branch", "-f", branch, rev)
            moved = True
            git(root, "checkout", "-q", branch)
        except GIT_ERRORS as e:
            if backup and not backup_existed and not moved:
                with contextlib.suppress(*GIT_ERRORS):
                    git(root, "update-ref", "-d", backup)
            if emit is not None:
                emit(t("pauseartifacts.branch_reattach_failed", branch=branch, error=e), Level.WARNING)


def _published_head(root: Path, branch: str) -> str:
    """The commit origin carries on ``branch``, best effort (``""``: the branch is not published or unknown here).

    The tracking ref is synced first (issue #850): a pause can outlive the last fetch and another run may push
    the branch meanwhile (ADR 0106), so a stale or missing ref must not hide the published head. A failed sync
    (no network, no credential) leaves the tracking ref as it is."""
    if not branch:
        return ""
    try:
        with repo_lock(root):  # the sync fetches: not parallel to another fetch/worktree op (issue #460)
            sync_tracking_ref(root, branch)
    except GIT_ERRORS:
        pass
    try:
        return git(root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{ORIGIN}/{branch}^{{commit}}").strip()
    except GIT_ERRORS:
        return ""


def _saved_head(root: Path, branch: str, head: str) -> str:
    """The commit the pause artifact saves as the run's head (issue #850).

    ``head`` stands — except when origin already carries ``branch`` and ``head`` is a re-commit of the change
    that published head carries (same tree, different SHA, no descent): saving it makes the resume re-attach the
    branch to a commit the remote branch does not descend from, and every later squash push refuses on its
    ancestor check. The published head is saved instead, so the resume re-attaches the branch there and the next
    push's ancestor check holds. Any other divergence keeps ``head`` — a real divergence is for the push to
    refuse (with its diagnostics), not for the pause to rewrite it."""
    remote = _published_head(root, branch)
    if not remote or remote == head:
        return head
    try:
        git(root, "merge-base", "--is-ancestor", remote, head)
        return head  # the saved history descends from the published head: the push's ancestor check holds
    except GIT_ERRORS:
        pass
    try:
        tree = git(root, "rev-parse", f"{head}^{{tree}}").strip()
        remote_tree = git(root, "rev-parse", f"{remote}^{{tree}}").strip()
    except GIT_ERRORS:
        return head
    return remote if tree == remote_tree else head


def _ensure_pushed_commit(root: Path, sha: str, branch: str) -> None:
    """Make sure ``sha`` exists in ``root``'s repository, fetching ``branch`` from origin when it is missing.

    A failed fetch or lookup raises :class:`WorkspaceReconcileError`: the resume cannot continue on a stale base."""
    try:
        git(root, "cat-file", "-e", f"{sha}^{{commit}}")
        return
    except GIT_ERRORS:
        pass
    try:
        with repo_lock(root):
            _git_fetch(root, branch or None)
        git(root, "cat-file", "-e", f"{sha}^{{commit}}")
    except GIT_ERRORS as e:
        raise WorkspaceReconcileError(t("pauseartifacts.workspace_commit_unreadable", error=e)) from e


def _verify_pushed_tree(root: Path, pushed_sha: str, run_commit: str) -> None:
    """Refuse a pushed commit whose tree differs from the run's commit; name both commits in the error."""
    if not run_commit:
        raise WorkspaceReconcileError(t("pauseartifacts.workspace_commit_unknown", pushed=pushed_sha))
    try:
        pushed_tree = git(root, "rev-parse", f"{pushed_sha}^{{tree}}").strip()
        run_tree = git(root, "rev-parse", f"{run_commit}^{{tree}}").strip()
    except GIT_ERRORS as e:
        raise WorkspaceReconcileError(t("pauseartifacts.workspace_commit_unreadable", error=e)) from e
    if pushed_tree != run_tree:
        raise WorkspaceReconcileError(
            t(
                "pauseartifacts.workspace_tree_mismatch",
                pushed=pushed_sha,
                pushed_tree=pushed_tree,
                run=run_commit,
                run_tree=run_tree,
            )
        )


def reconcile_pushed_workspace(
    project: str,
    run_id: str,
    base: Path,
    branch: str,
    pushed_sha: str,
    *,
    run_head: str = "",
) -> None:
    """Move the run's branch and HEAD to the pushed commit after restore (ADR 0078 stage 3, #339).

    Checks the pushed commit's tree against the run's commit (the worktree HEAD, or ``run_head`` when detached)
    first; a mismatch raises :class:`WorkspaceReconcileError` without changing the worktree. A detached HEAD stays
    detached at the pushed commit; an attached branch moves to it."""
    root = _workspace_root(project, run_id, base)
    try:
        head = git(root, "rev-parse", "--verify", "HEAD^{commit}").strip()
    except GIT_ERRORS:
        head = ""
    if run_head and head and head not in (run_head, pushed_sha):
        raise WorkspaceReconcileError(
            t("pauseartifacts.workspace_not_restored", head=head, run=run_head, pushed=pushed_sha)
        )
    _ensure_pushed_commit(root, pushed_sha, branch)
    _verify_pushed_tree(root, pushed_sha, head or run_head)
    with repo_lock(root):
        git(root, "reset", "--soft", pushed_sha)


def restore_workspace(
    project: str,
    run_id: str,
    base: Path,
    store: ArtifactStore,
    *,
    expected_digest: str = "",
    emit: Callable[[str, Level], None] | None = None,
    pushed_sha: str = "",
    pushed_branch: str = "",
    run_head: str = "",
) -> bool:
    """Restore the workspace artifact into the run's worktree; ``False`` if there is none. Raises on bad data.

    ``emit`` receives a warning at ``Level.WARNING`` when re-attaching the saved branch fails (the restore then
    stays detached). The branch is re-attached at the saved commit (ADR 0106); a pause saves the published head
    over a same-tree re-commit of it, so the resumed branch does not diverge from origin (#850). ``pushed_sha``:
    an approved ``git_push`` commit the resumed workspace is reconciled to instead (the pushed tree must match
    the run's commit, else :class:`WorkspaceReconcileError` is raised before anything is overwritten; a detached
    HEAD stays detached at the pushed commit, #334/#339)."""
    try:
        raw = store.get(project, run_id, ArtifactKind.WORKSPACE_BUNDLE)
    except ArtifactNotFound:
        return False
    if expected_digest and _digest(raw) != expected_digest:
        raise ArtifactStoreError(t("pauseartifacts.workspace_digest_mismatch"))
    meta, bundle, tar_bytes = _parse_workspace(raw)
    # Extract and validate the archive before touching the existing worktree or its git state.
    with tempfile.TemporaryDirectory(prefix="fabrikant-pause-") as tmp:
        staged = Path(tmp) / "workspace"
        staged.mkdir()
        _extract_workspace(tar_bytes, staged)
        root = _workspace_root(project, run_id, base)
        head, branch = meta.get("head", ""), meta.get("branch", "")
        if head or pushed_sha:
            # Restore commits not on origin (the bundle has them), verify a pushed commit, then put the worktree
            # on the saved branch (or stay detached).
            ref = f"{_PAUSE_REF_PREFIX}{run_id}"
            if bundle:
                bundle_path = Path(tmp) / "workspace.bundle"
                bundle_path.write_bytes(bundle)
                with repo_lock(root):  # shared repo: not parallel to worktree add/fetch (issue #460)
                    git(root, "fetch", "-q", str(bundle_path), f"+{ref}:{ref}")
            try:
                if pushed_sha:
                    _ensure_pushed_commit(root, pushed_sha, pushed_branch or branch)
                    _verify_pushed_tree(root, pushed_sha, head or run_head)
                    rev = pushed_sha
                else:
                    rev = ref if bundle else head
                try:
                    # `checkout -B` resets the branch even when another worktree holds it on older git; detach
                    # first and let `branch -f` refuse while another worktree checks the branch out (a second run
                    # on the same PR, issue #709). Then stay detached at the saved commit instead of failing the
                    # restore; a later merge step still notices the PR head moved on the code host.
                    _reattach_branch(root, run_id, branch, rev, emit)
                finally:
                    if bundle:
                        with contextlib.suppress(*GIT_ERRORS), repo_lock(root):
                            git(root, "update-ref", "-d", ref)
            except BaseException:
                if bundle:
                    with contextlib.suppress(*GIT_ERRORS), repo_lock(root):
                        git(root, "update-ref", "-d", ref)
                raise
        # Replace every worktree file except git metadata with the staged archive.
        root.mkdir(parents=True, exist_ok=True)
        for entry in list(root.iterdir()):
            if entry.name == ".git":
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink(missing_ok=True)
        for entry in staged.iterdir():
            shutil.move(str(entry), str(root / entry.name))
    if head or pushed_sha:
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
    fields: dict[str, str] | None = None,
) -> bool:
    """Store the workspace and agent-state artifacts of a paused run; best effort (never raises).

    ``fields``, when given, receives the artifact store name and the digests of the artifacts actually stored (the
    caller records them on the run record so a later restore can verify what it reads)."""
    ok = True
    if base is not None:
        try:
            data = workspace_bundle(project, run_id, base)
            store.put(project, run_id, ArtifactKind.WORKSPACE_BUNDLE, data)
            if fields is not None:
                fields.update({STORE_FIELD: store.name.value, DIGEST_FIELD: _digest(data)})
        except (OSError, subprocess.SubprocessError, GitError, ArtifactError, ValueError) as e:
            ok = False
            if emit is not None and messages:
                emit(messages[1].format(error=e))
    try:
        state = agent_state or AgentState()
        data = state.to_bytes()
        store.put(project, run_id, ArtifactKind.AGENT_STATE, data)
        if fields is not None:
            fields.update({STORE_FIELD: store.name.value, AGENT_DIGEST_FIELD: _digest(data)})
    except (OSError, ArtifactError, AgentStateError) as e:
        ok = False
        if emit is not None and messages:
            emit(messages[1].format(error=e))
    if ok and emit is not None and messages:
        emit(messages[0].format(run_id=run_id))
    return ok


def delete_pause_artifacts(project: str, run_id: str, store: ArtifactStore) -> None:
    """Delete a paused run's workspace bundle and agent state from ``store`` (idempotent; store errors propagate)."""
    for kind in PAUSE_ARTIFACT_KINDS:
        store.delete(project, run_id, kind)


def load_agent_state(
    project: str,
    run_id: str,
    store: ArtifactStore,
    *,
    expected_digest: str = "",
) -> AgentState | None:
    """The stored agent state of a paused run, or ``None`` when there is none/invalid (best effort).

    With ``expected_digest`` a payload whose bytes differ is refused with :class:`ArtifactStoreError` (a corrupt or
    replaced artifact is never applied silently)."""
    try:
        raw = store.get(project, run_id, ArtifactKind.AGENT_STATE)
    except (ArtifactNotFound, ArtifactError, OSError):
        return None
    if expected_digest and _digest(raw) != expected_digest:
        raise ArtifactStoreError(t("pauseartifacts.agent_state_digest_mismatch"))
    try:
        return AgentState.from_bytes(raw)
    except (ArtifactError, AgentStateError, OSError):
        return None
