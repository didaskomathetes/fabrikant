"""Step artifacts: declared outputs/inputs of a step, bound to the worktree tree hash.

A shell step declares produced files as ``artifacts: [{kind, path}]`` and later steps declare
``inputs: [{kind, path}]``. After a successful producer step the engine stores each file through the
run-artifacts port (:mod:`fabrikant.runartifacts`, ADR 0082) together with the git tree hash of the
worktree the step ran on. Before a consumer step the artifact is placed into its workdir only when the
current worktree tree hash matches — otherwise the file stays absent (never stale data).

Kinds are free names chosen by the spec (e.g. ``coverage``); the engine never special-cases one.
Paths are relative to the step's workdir, must stay inside it, and are excluded from the tree hash so
the artifact itself never invalidates the binding. Artifacts are limited by the port's
:data:`~fabrikant.runartifacts.MAX_BYTES`.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import cancellation, hosting, pushtarget, runartifacts
from .config import HARNESS_DIR, HARNESS_PRIVATE_DIR
from .context import _substitute
from .gitops import stage as gitstage
from .i18n import t

log = logging.getLogger(__name__)

ARTIFACTS_KEY = "artifacts"
INPUTS_KEY = "inputs"
_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MAGIC = b"fabrikant-step-artifact-v1\n"


@dataclass(frozen=True)
class StepArtifact:
    """One declared artifact: a free ``kind`` name and a workdir-relative ``path``."""

    kind: str
    path: str


def _parse_entries(raw: object, where: str) -> tuple[list[StepArtifact], list[str]]:
    """Parse and validate a step's ``artifacts``/``inputs`` list; (entries, errors)."""
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], [t("specs.step_artifacts_must_be_a_list", where=where)]
    entries: list[StepArtifact] = []
    errors: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        ewhere = f"{where}[{i}]"
        if not isinstance(item, Mapping):
            errors.append(t("specs.step_artifact_must_be_a_mapping", where=ewhere))
            continue
        kind, path = item.get("kind"), item.get("path")
        if not isinstance(kind, str) or not _KIND_RE.fullmatch(kind):
            errors.append(t("specs.step_artifact_invalid_kind", where=ewhere, kind=kind))
            continue
        if kind in seen:
            errors.append(t("specs.step_artifact_duplicate_kind", where=ewhere, kind=kind))
            continue
        if not isinstance(path, str) or not _safe_relative(path):
            errors.append(t("specs.step_artifact_invalid_path", where=ewhere, path=path))
            continue
        seen.add(kind)
        entries.append(StepArtifact(kind=kind, path=path))
    return entries, errors


def validate_step_artifacts(step: Mapping[str, object], where: str) -> list[str]:
    """Semantic validation of a shell step's ``artifacts`` and ``inputs`` keys."""
    errors: list[str] = []
    for key in (ARTIFACTS_KEY, INPUTS_KEY):
        _, errs = _parse_entries(step.get(key), f"{where} {key}")
        errors += errs
    return errors


def parse(step: Mapping[str, object], key: str) -> list[StepArtifact]:
    """The valid declared entries of ``step[key]`` (spec validation reports malformed ones)."""
    entries, _ = _parse_entries(step.get(key), key)
    return entries


def _safe_relative(path: str) -> bool:
    """A non-empty relative POSIX path that stays inside its workdir and never touches ``.git``.

    The ``.git`` check is case-insensitive (case-insensitive filesystems treat ``.GIT`` alike)."""
    if not path or "\\" in path or "\x00" in path:
        return False
    pure = PurePosixPath(path)
    return not (pure.is_absolute() or any(part in ("", ".", "..") or part.lower() == ".git" for part in pure.parts))


def _checked_target(workdir: str, path: str) -> Path:
    """Lexical target of ``path`` under the real ``workdir``; reject escapes through ``..`` or symlinks.

    The final component is not resolved for the operation itself (unlink removes a symlink, not its target), but
    its real target must stay inside the real workdir (also for broken symlinks and symlinked parents)."""
    if not _safe_relative(path):
        raise OSError(t("steps.shell.artifact_outside_worktree", path=path))
    real_wd = os.path.realpath(workdir)
    target = os.path.join(real_wd, *PurePosixPath(path).parts)
    if os.path.commonpath((real_wd, os.path.realpath(target))) != real_wd:
        raise OSError(t("steps.shell.artifact_outside_worktree", path=path))
    return Path(target)


def _git(top: str, *args: str, env: Mapping[str, str] | None = None, input_bytes: bytes | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", top, *args],
        env=env,
        input=input_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise OSError(proc.stderr.decode(errors="replace").strip() or f"git {' '.join(args)} failed")
    return proc.stdout.decode(errors="surrogateescape")


def _top_and_relative(workdir: str, paths: Iterable[str]) -> tuple[str, list[str]]:
    """Worktree root of ``workdir`` and the artifact paths relative to it."""
    top = _git(workdir, "rev-parse", "--show-toplevel").strip()
    if not top:
        raise OSError(t("steps.shell.not_a_git_worktree", workdir=workdir))
    top_real = os.path.realpath(top)
    wd_real = os.path.realpath(workdir)
    if wd_real != top_real and not wd_real.startswith(top_real + os.sep):
        raise OSError(t("steps.shell.artifact_outside_worktree", path=workdir))
    rels = []
    for path in paths:
        if not _safe_relative(path):
            raise OSError(t("steps.shell.artifact_outside_worktree", path=path))
        rel = os.path.relpath(os.path.join(wd_real, path), top_real)
        if rel == "." or rel.startswith(".." + os.sep) or rel == ".." or os.path.isabs(rel):
            raise OSError(t("steps.shell.artifact_outside_worktree", path=path))
        rels.append(rel.replace(os.sep, "/"))
    return top, rels


def tree_hash(workdir: str, exclude_paths: Iterable[str] = ()) -> str:
    """Git tree hash of the workdir's current state (tracked + untracked, minus ignored, artifacts and harness).

    The harness exchange/private directories (``config.HARNESS_DIR``, ``config.HARNESS_PRIVATE_DIR``) carry
    per-step state and sandbox exchange files; they never belong to the scanned worktree. Uses a temporary
    index, so the worktree's index and HEAD stay untouched. A commit made between two steps with no content
    change keeps the same hash; a code change changes it."""
    top, excluded = _top_and_relative(workdir, exclude_paths)
    excluded = [*excluded, HARNESS_DIR, HARNESS_PRIVATE_DIR]
    with tempfile.TemporaryDirectory(prefix="fabrikant-tree-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _git(top, "read-tree", "HEAD", env=env)
        plan = gitstage.add_all_plan(top)
        for path in plan.skipped:
            log.warning(t("gitstage.nested_repo_skipped", path=path))
        _git(top, *plan.args, env={**env, **plan.env})
        for path in excluded:
            subprocess.run(
                ["git", "-C", top, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", path],
                env=env,
                capture_output=True,
                check=False,
            )
        return _git(top, "write-tree", env=env).strip()


def _encode(tree: str, data: bytes) -> bytes:
    return _MAGIC + tree.encode("ascii") + b"\n" + data


def _decode(raw: bytes) -> tuple[str, bytes] | None:
    if not raw.startswith(_MAGIC):
        return None
    rest = raw[len(_MAGIC) :]
    head, sep, data = rest.partition(b"\n")
    if not sep or not head:
        return None
    return head.decode("ascii", errors="replace"), data


def store_outputs(
    project: str,
    run_id: str,
    workdir: str,
    entries: list[StepArtifact],
    emit,
    staged: Mapping[str, bytes] | None = None,
    sandboxed: bool = False,
) -> None:
    """Store a successful step's declared artifacts with the current worktree tree hash (best effort).

    A sandboxed step (or a call that passes a staged mapping, even an empty one) reads only ``staged``: a path
    missing there is ``artifact_missing`` and the host workdir file is never read (never stale host data)."""
    if not entries:
        return
    try:
        store = runartifacts.configured_store()
        tree = tree_hash(workdir, [e.path for e in entries])
    except (OSError, runartifacts.ArtifactError) as e:
        emit(f"  ⚠ {t('steps.shell.artifact_not_stored', kind=', '.join(e.kind for e in entries), error=e)}")
        return
    for entry in entries:
        try:
            target = _checked_target(workdir, entry.path)
        except OSError as e:
            emit(f"  ⚠ {t('steps.shell.artifact_not_stored', kind=entry.kind, error=e)}")
            continue
        try:
            if sandboxed or staged is not None:
                data = (staged or {}).get(entry.path)
                if data is None:
                    emit(f"  ⚠ {t('steps.shell.artifact_missing', kind=entry.kind, path=entry.path)}")
                    continue
            elif target.is_file():
                data = target.read_bytes()
            else:
                emit(f"  ⚠ {t('steps.shell.artifact_missing', kind=entry.kind, path=entry.path)}")
                continue
            payload = _encode(tree, data)
            store.put(project, run_id, runartifacts.step_kind(entry.kind), payload)
        except (OSError, runartifacts.ArtifactError) as e:
            emit(f"  ⚠ {t('steps.shell.artifact_not_stored', kind=entry.kind, error=e)}")
            continue
        emit(f"  ℹ {t('steps.shell.artifact_stored', kind=entry.kind, path=entry.path)}")


def _first_text(mapping: Mapping[str, object] | None, keys: Iterable[str]) -> str:
    """The first non-empty string value among ``keys`` (stripped), or ``""``."""
    for key in keys:
        value = (mapping or {}).get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _step_value(step: Mapping[str, object] | None, keys: Iterable[str], ctx: Mapping[str, object]) -> str:
    """A step field substituted from the run context; unresolved placeholders count as absent."""
    raw = _first_text(step, keys)
    if not raw:
        return ""
    value = _substitute(raw, dict(ctx)).strip()
    return "" if not value or ("{" in value and "}" in value) else value


def get_provider(*args, **kwargs):
    """The code-host provider for a repository (thin wrapper over :func:`fabrikant.hosting.get_provider`)."""
    return hosting.get_provider(*args, **kwargs)


def _provider_head(repo: str, number: str) -> str:
    """Head branch of PR ``number`` in ``repo`` through the code-host provider (best effort)."""
    try:
        provider = get_provider(repo)
        return str(provider.get_pr(repo, int(number)).head_ref or "").strip()
    except cancellation.RunCanceled:
        raise
    except Exception as e:  # noqa: BLE001 - artifact fallback never fails a step
        raise LookupError(f"provider lookup failed: {e}") from e


def resolve_branch(
    ctx: Mapping[str, object] | None = None,
    step: Mapping[str, object] | None = None,
    *,
    branch: str | None = None,
) -> tuple[str, str]:
    """Resolve the branch scope for a consumer step's input fallback; ``(branch, unresolved_reason)``.

    Order: the run's own bound push branch; the PR head branch already in the run context
    (``pr_head_ref``/``pr_head_branch``); the PR head branch through the provider from the repository
    and PR number supplied by the step or run context. Any missing value or lookup failure returns
    ``("", reason)`` and never raises (a cancelled run is re-raised)."""
    context = ctx or {}
    if branch is not None:
        return (branch.strip(), "") if branch.strip() else ("", "branch could not be resolved: empty branch")
    target = pushtarget.current()
    bound = ""
    if target is not None:
        bound = target.branch
        if not bound:
            with contextlib.suppress(Exception):
                bound = pushtarget.run_branch(target.project, target.run_id)
    bound = bound or _first_text(context, ("push_branch",))
    if bound:
        return bound, ""
    head = _first_text(context, ("pr_head_ref", "pr_head_branch"))
    if head:
        return head, ""
    repo = _step_value(step, ("repo", "repository"), context) or _first_text(context, ("repository", "repo", "github"))
    if not repo:
        spec = hosting.current_spec()
        repo = str(spec.get("github") or "").strip() if isinstance(spec, Mapping) else ""
    number = _step_value(step, ("pr", "pr_number"), context) or _first_text(context, ("pr_number", "pr"))
    if not number:
        url = _first_text(context, ("pr_url",))
        match = re.search(r"/(?:pull|merge_requests)/(\d+)(?:[/?#]|$)", url)
        number = match.group(1) if match else ""
    if not repo or not number:
        missing = "repository" if not repo else "PR number"
        return "", f"not-stored; branch could not be resolved: missing {missing}"
    if not number.isdigit():
        return "", f"branch could not be resolved: invalid PR number {number!r}"
    try:
        resolved = _provider_head(repo, number)
    except LookupError as e:
        return "", f"branch could not be resolved: {e}"
    if not resolved:
        return "", f"branch could not be resolved: provider returned no head branch for {repo}#{number}"
    return resolved, ""


def _validate_payload(payload: bytes, current: str) -> tuple[str, bytes | None]:
    """Decode an artifact payload and check its tree hash; ``(error_reason, data)``."""
    decoded = _decode(payload)
    if decoded is None:
        return "invalid", None
    tree, data = decoded
    if tree != current:
        return "tree-changed", None
    return "", data


def load_inputs(
    project: str,
    run_id: str,
    workdir: str,
    entries: list[StepArtifact],
    emit,
    *,
    ctx: Mapping[str, object] | None = None,
    step: Mapping[str, object] | None = None,
    branch: str | None = None,
) -> list[tuple[str, bytes]]:
    """Place declared input artifacts into the workdir when their tree hash matches the current tree.

    The run-scoped entry is tried first; only a run-scoped miss falls back to the branch scope resolved
    by :func:`resolve_branch` (bound push branch, PR head in context, provider lookup). An absent,
    stale (different tree), invalid, expired or unresolvable artifact leaves the destination file absent
    and logs why (best effort: never fails the step). Returns the restored ``(path, bytes)`` pairs."""
    restored: list[tuple[str, bytes]] = []
    if not entries:
        return restored
    try:
        store = runartifacts.configured_store()
        current = tree_hash(workdir, [e.path for e in entries])
    except (OSError, runartifacts.ArtifactError) as e:
        emit(f"  ⚠ {t('steps.shell.input_absent', kind=', '.join(e.kind for e in entries), reason=e)}")
        return restored
    branch_resolved: tuple[str, str] | None = None
    for entry in entries:
        try:
            target = _checked_target(workdir, entry.path)
        except OSError as e:
            emit(f"  ⚠ {t('steps.shell.input_absent', kind=entry.kind, reason=e)}")
            continue
        if (target.exists() or target.is_symlink()) and not target.is_dir():
            target.unlink()
        kind = runartifacts.step_kind(entry.kind)
        source = "run"
        branch_name = ""
        try:
            payload = store.get(project, run_id, kind)
        except runartifacts.ArtifactNotFound:
            if branch_resolved is None:
                branch_resolved = resolve_branch(ctx, step, branch=branch)
            branch_name, unresolved = branch_resolved
            if not branch_name:
                emit(f"  ⚠ {t('steps.shell.input_absent_reason', kind=entry.kind, path=entry.path, reason=unresolved)}")
                continue
            try:
                payload = store.get_branch(project, branch_name, kind)
            except runartifacts.ArtifactExpired:
                emit(
                    f"  ⚠ {t('steps.shell.input_absent_branch', kind=entry.kind, path=entry.path, branch=branch_name, reason='expired')}"
                )
                continue
            except runartifacts.ArtifactNotFound:
                emit(
                    f"  ⚠ {t('steps.shell.input_absent_branch', kind=entry.kind, path=entry.path, branch=branch_name, reason='not-stored')}"
                )
                continue
            except (OSError, runartifacts.ArtifactError) as e:
                emit(
                    f"  ⚠ {t('steps.shell.input_absent_branch', kind=entry.kind, path=entry.path, branch=branch_name, reason=e)}"
                )
                continue
            source = "branch"
        except (OSError, runartifacts.ArtifactError) as e:
            emit(f"  ⚠ {t('steps.shell.input_absent', kind=entry.kind, reason=e)}")
            continue
        reason, data = _validate_payload(payload, current)
        if reason or data is None:
            if source == "branch":
                emit(
                    f"  ⚠ {t('steps.shell.input_absent_branch', kind=entry.kind, path=entry.path, branch=branch_name, reason=reason)}"
                )
            else:
                emit(f"  ⚠ {t('steps.shell.input_absent_reason', kind=entry.kind, path=entry.path, reason=reason)}")
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as e:
            emit(f"  ⚠ {t('steps.shell.input_absent', kind=entry.kind, reason=e)}")
            continue
        restored.append((entry.path, data))
        if source == "branch":
            emit(f"  ℹ {t('steps.shell.input_restored_branch', kind=entry.kind, path=entry.path, branch=branch_name)}")
        else:
            emit(f"  ℹ {t('steps.shell.input_restored', kind=entry.kind, path=entry.path)}")
    return restored


def _harness_root(workdir: str) -> Path:
    """The harness directory at the worktree root (carried through the sandbox exchange)."""
    top, _ = _top_and_relative(workdir, [])
    return Path(top) / HARNESS_DIR


def stage_sandbox_exchange(
    workdir: str, inputs: list[tuple[str, bytes]], outputs: list[StepArtifact], token: str
) -> tuple[Path, list[tuple[str, str]], list[tuple[str, str]]]:
    """Stage inputs/output descriptions under the harness dir for a sandboxed shell step.

    Returns ``(stage_dir, input_pairs, output_pairs)`` where each pair is ``(harness file, workdir path)``.
    ``stage_dir`` lives under the exchange's carried harness directory, so git-ignored artifacts travel."""
    stage = _harness_root(workdir) / "step-exchange" / token
    input_pairs: list[tuple[str, str]] = []
    output_pairs: list[tuple[str, str]] = []
    try:
        for i, (path, data) in enumerate(inputs):
            staged = stage / "in" / str(i)
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(data)
            input_pairs.append((f"in/{i}", path))
        for i, entry in enumerate(outputs):
            (stage / "out").mkdir(parents=True, exist_ok=True)
            output_pairs.append((f"out/{i}", entry.path))
    except OSError:
        cleanup_stage(stage)  # a partial stage must not survive as stale exchange state
        raise
    return stage, input_pairs, output_pairs


def sandbox_command(
    cmd: str,
    token: str,
    input_pairs: list[tuple[str, str]],
    output_pairs: list[tuple[str, str]],
) -> str:
    """Wrap ``cmd`` so staged inputs enter the container workdir before it and outputs are saved after it.

    Outputs are copied in an EXIT trap, preserving the command's exit code even when it fails. The
    staged files travel back inside the harness directory (the exchange carries it regardless of ignores)."""
    rel = f"{HARNESS_DIR}/step-exchange/{token}"
    setup = []
    for staged, path in input_pairs:
        dest = shlex.quote(path)
        setup.append(f'mkdir -p "$(dirname {dest})" && cp -f "$__fabrikant_stage/{staged}" {dest}')
    capture = []
    for staged, path in output_pairs:
        src = shlex.quote(path)
        capture.append(f'cp -f -- {src} "$__fabrikant_stage/{staged}" 2>/dev/null || true')
    before = ""
    if input_pairs:
        before = (
            f"__fabrikant_root=$(git rev-parse --show-toplevel 2>/dev/null || echo .); "
            f'__fabrikant_stage="$__fabrikant_root/{rel}"; ' + " && ".join(setup) + "; "
        )
    after = ""
    if output_pairs:
        after = (
            f"rc=$?; __fabrikant_root=$(git rev-parse --show-toplevel 2>/dev/null || echo .); "
            f'__fabrikant_stage="$__fabrikant_root/{rel}"; mkdir -p "$__fabrikant_stage/out" 2>/dev/null; '
            + "; ".join(capture)
            + "; exit $rc"
        )
        return f"trap {shlex.quote(after)} EXIT\n{before}{cmd}"
    return f"{before}{cmd}"


def collect_sandbox_outputs(stage: Path, entries: list[StepArtifact]) -> dict[str, bytes]:
    """Read the staged outputs captured by :func:`sandbox_command` (missing ones are omitted)."""
    found: dict[str, bytes] = {}
    for i, entry in enumerate(entries):
        path = stage / "out" / str(i)
        if path.is_file():
            with contextlib.suppress(OSError):
                found[entry.path] = path.read_bytes()
    return found


def cleanup_stage(stage: Path | None) -> None:
    """Remove a staging directory (best effort)."""
    if stage is not None:
        shutil.rmtree(stage, ignore_errors=True)
