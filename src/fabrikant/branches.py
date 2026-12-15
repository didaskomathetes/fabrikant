"""Branch overrides: switch a project's target branch at runtime (UI).

The spec YAML stays the canonical default. An override in the store
(``branch_overrides`` table, ADR 0034 follow-up: remaining state) is laid over
it at spec load, without touching the YAML file (incl. comments). The worktree
syncs to ``origin/<branch>`` on the next run (gitops.ensure_worktree). ADR 0004.

The legacy file ``state/branch-overrides.json`` is imported once on first use
and then renamed aside (``.migrated``) — no dual write.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path

from . import config
from .gitenv import hardened_git_env
from .runstore import STORE, RunStoreError

_imported: set[Path] = set()  # legacy files already imported by this process


def _overrides_path() -> Path:
    """Legacy (pre-store) overrides file; imported once by :func:`_ensure_imported`."""
    return config.STATE_DIR / "branch-overrides.json"


def _ensure_imported() -> None:
    """One-off import of the legacy JSON file into the store (then rename aside).

    Runs on first use per process; cross-process races are harmless (rows are
    written with an atomic ``if_absent`` upsert and the rename is best-effort).
    A broken/unreadable legacy file imports as empty — the pre-store behaviour
    — and is still renamed aside so it cannot shadow the store. A store error
    (e.g. a transient DB failure) is different: the path is **not** recorded
    as imported and the file is **not** renamed, so the next call retries the
    import instead of silently skipping it for this process's lifetime."""
    path = _overrides_path()
    if path in _imported or not path.is_file():
        return
    try:
        _import_legacy(path)
    except RunStoreError:
        return  # transient store failure: retry on the next call (not marked, not renamed)
    except OSError:
        pass  # unreadable legacy file: imports as empty (pre-store behaviour), renamed aside below
    _imported.add(path)
    with contextlib.suppress(OSError):
        path.rename(path.with_suffix(path.suffix + ".migrated"))


def _import_legacy(path: Path) -> None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    for project, branch in data.items():
        # Skip malformed entries (empty project/branch): one bad row must not abort the import
        # (the DB CHECK would raise otherwise — the pre-store code simply ignored such entries).
        if isinstance(project, str) and project and isinstance(branch, str) and branch:
            STORE.branch_override_put(project, branch, if_absent=True)


def load_overrides() -> dict[str, str]:
    """Read the branch overrides (project → branch) from the store."""
    _ensure_imported()
    return STORE.branch_overrides()


def save_override(project: str, branch: str) -> None:
    """Sets/updates the branch override for a project. Empty project or branch: :class:`ValueError`."""
    if not project or not branch:
        raise ValueError("project and branch must not be empty")
    _ensure_imported()
    STORE.branch_override_put(project, branch)


def clear_override(project: str) -> None:
    """Removes the branch override (the project falls back to the spec default)."""
    _ensure_imported()
    STORE.branch_override_delete(project)


def apply_overrides(specs: dict[str, dict]) -> dict[str, dict]:
    """Lays branch overrides onto loaded specs (``repo.branch``) — mutates in place.

    Called by ``specs.load_projects()`` so all consumers
    (server, engine, CLI) see the override. Broken specs (``_error``) and
    projects without ``repo`` stay unchanged.
    """
    ov = load_overrides()
    if not ov:
        return specs
    for name, spec in specs.items():
        if spec.get("_error") or name not in ov:
            continue
        repo = spec.get("repo")
        if isinstance(repo, dict):
            repo["branch"] = ov[name]
    return specs


def list_branches(repo_root: str | Path) -> list[str]:
    """Local + remote branches (without ``origin/HEAD``), deduplicated, sorted.

    Remote names are reduced to the short name (``origin/main`` → ``main``),
    so local and remote branches are not listed twice. No repo /
    error → empty list (the UI then shows only the current branch).
    """
    p = subprocess.run(
        ["git", "-C", str(repo_root), "branch", "-a", "--format=%(refname:short)"],
        capture_output=True,
        text=True,
        timeout=30,
        env=hardened_git_env(),
    )
    if p.returncode != 0:
        return []
    seen: dict[str, None] = {}
    for line in p.stdout.splitlines():
        b = line.strip()
        if not b or b.endswith("/HEAD"):
            continue
        seen.setdefault(b.removeprefix("origin/"), None)
    return sorted(seen)
