"""Shared agent state across parallel runs (ADR 0028).

Agent loops (review-pr, pr-reply) keep "already processed" in JSON files
under `<workdir>/state/`. Each run has its own worktree, so the source of
truth lives in `config.STATE_DIR/agent/<project>/`:

- `seed`: copies the shared state into the worktree at run start (or resume).
- `merge_back`: at run end (or on pause) transfers ONLY the run's changes
  into the shared state under lock — updates from parallel runs are not
  lost (key-wise merge instead of overwrite). A successfully merged file's
  local version becomes its snapshot; a failed merge keeps the old snapshot.

`seed` also adds `<workdir>/state/` locally to `info/exclude`: projects that
do not ignore the directory themselves would otherwise commit it via `git add :/`."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path

from . import config, gitops
from .filelock import locked
from .i18n import t

# Files (relative to `<workdir>/state/`) shared between runs.
SHARED_FILES = ("replied-comments.json", "reviewed-prs.json")
_SNAPSHOT_FILE = ".agent-state-snapshot.json"


class AgentStateError(ValueError):
    """State file is not a readable JSON object."""


def shared_dir(project: str) -> Path:
    return config.STATE_DIR / "agent" / project


def _load(p: Path) -> dict:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise AgentStateError(t("agent_state.invalid_agent_state_in", p=p, e=e)) from e
    if not isinstance(data, dict):
        raise AgentStateError(t("agent_state.invalid_agent_state_in_expected", p=p))
    return data


def _write(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def seed(project: str, workdir: Path) -> dict[str, dict]:
    """Seeds a new worktree, or preserves a resumed worktree.

    The snapshot is kept in the worktree: the original seed, or per file the local
    version last merged at a pause. A resume merges only changes made since then
    (ADR 0028).
    """
    state_dir = workdir / "state"
    gitops.exclude_dir_locally(workdir, "state")
    marker = state_dir / _SNAPSHOT_FILE
    stored = _load(marker) if marker.is_file() else {}
    has_stored_snapshot = marker.is_file() and isinstance(stored, dict)
    snapshot: dict[str, dict] = {}
    for name in SHARED_FILES:
        shared = shared_dir(project) / name
        with locked(shared):
            data = _load(shared)
        baseline = stored.get(name, data) if has_stored_snapshot else data
        snapshot[name] = baseline if isinstance(baseline, dict) else data
        local = state_dir / name
        if not has_stored_snapshot and data and not local.exists():
            _write(local, data)
    if not has_stored_snapshot:
        _write(marker, snapshot)
    return snapshot


def _merge_file(project: str, workdir: Path, name: str, snapshot: dict[str, dict]) -> bool:
    """Merge one state file into the shared state and update its snapshot entry; returns whether it was merged."""
    local_file = workdir / "state" / name
    if not local_file.is_file():
        return False
    local, base = _load(local_file), snapshot.get(name, {})
    shared = shared_dir(project) / name
    with locked(shared):
        merged = _load(shared)
        for k, v in local.items():
            if k not in base or base[k] != v:
                merged[k] = v
        for k in base.keys() - local.keys():  # deleted locally
            # Do not erase a value written by another run after this
            # run's snapshot; concurrent update/delete conflicts keep the
            # update regardless of merge order.
            if merged.get(k) == base[k]:
                merged.pop(k, None)
        _write(shared, merged)
    snapshot[name] = local
    return True


def merge_back(project: str, workdir: Path, snapshot: dict[str, dict] | None = None) -> None:
    """Transfers the run's changes (local vs. snapshot) into the shared state under lock.

    The snapshot is persisted in the worktree by :func:`seed`, so resumes after
    a process restart retain the baseline; an empty snapshot falls back to that
    persisted marker. After a file is merged successfully, the run's local
    version becomes its snapshot (the merged shared state may contain updates
    from other runs); a failed merge keeps the old snapshot. Both files are
    merged independently: a failure in one does not stop the other (ADR 0028,
    issue #50)."""
    update_snapshot = snapshot is not None
    marker = workdir / "state" / _SNAPSHOT_FILE
    snapshot = snapshot or _load(marker)
    errors: list[OSError | ValueError] = []
    for name in SHARED_FILES:
        try:
            merged = _merge_file(project, workdir, name, snapshot)
            if merged and update_snapshot:
                _write(marker, snapshot)
        except (OSError, ValueError) as e:
            errors.append(e)
    if errors:
        raise errors[0]
