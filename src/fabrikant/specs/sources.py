"""Spec sources: search path, spec in the target repo, register, path resolution (ADR 0047).

Order (first hit wins, name duplicates are reported by `fabrikant validate`):
1. `FABRIKANT_PROJECTS_PATH` (colon-separated; folders with `*.fabrikant.yaml` or
   target repo with `.fabrikant/fabrikant.yaml`)
2. `config.PROJECTS_DIR` (= `FABRIKANT_DATA/projects`)
3. target repos registered via `fabrikant project add`
4. bundled examples (`config.BUNDLED_PROJECTS_DIR`)
"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .. import config, gitops
from ..i18n import t

TARGET_SPEC_DIR_NAMES = frozenset(p.parent.name for p in config.TARGET_SPEC_RELPATHS)
_SCRIPT_PATH_RE = re.compile(r"(?<![\w./-])(?:\./)?scripts/[\w./-]+")


def _dir_specs(d: Path) -> list[Path]:
    """Spec files of a folder (yaml before json, each sorted) or the target-repo spec."""
    found = [f for pattern in config.SPEC_GLOBS for f in sorted(d.glob(pattern))]
    for relpath in config.TARGET_SPEC_RELPATHS:
        target = d / relpath
        if target.is_file():
            found.append(target)
    return found


def registered_targets() -> list[Path]:
    """Target repos known via `register_target` (in registration order)."""
    try:
        data = json.loads(config.REGISTRY_FILE.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):  # a corrupt registry must not cripple load_projects()
        return []
    return [Path(p) for p in data if isinstance(p, str)]


def _write_registry(roots: list[str]) -> None:
    """Atomically write the target-repo registry."""
    registry = config.REGISTRY_FILE
    registry.parent.mkdir(parents=True, exist_ok=True)
    tmp = registry.with_suffix(".tmp")
    tmp.write_text(json.dumps(roots, indent=2) + "\n")
    tmp.replace(registry)  # atomic: no half-written register after a crash


def register_target(path: str | Path, *, paused: bool = False, actor: str = "unknown") -> Path:
    """Register a target repo (idempotent); requires `.fabrikant/fabrikant.yaml`. Returns the spec file.

    With ``paused=True`` the project is paused before the registry entry becomes visible
    (ADR 0019) — so a scheduler tick between registry write and pause cannot see the project
    active and start reconcile runs for every open issue/PR. If writing the registry fails,
    the pause is rolled back.
    """
    root = Path(path).expanduser().resolve()
    spec = next(
        (root / r for r in config.TARGET_SPEC_RELPATHS if (root / r).is_file()), root / config.TARGET_SPEC_RELPATH
    )
    if not spec.is_file():
        raise ValueError(t("spec_sources.no_spec_found", spec=spec))
    known = [str(p) for p in registered_targets()]
    added = str(root) not in known
    from . import core  # local import: core imports sources at module level

    project = core.load_spec(spec)["name"]  # validate before touching the pause or the registry
    gitops.exclude_harness_dirs_locally(root)
    previous = None
    if paused:
        from .. import pause

        previous = pause.get_state(project)
        pause.set_state(project, None, pause.PAUSED, actor=actor, validate=False)
    if added:
        try:
            _write_registry([*known, str(root)])
        except Exception:
            if paused and previous is not None:
                with contextlib.suppress(Exception):
                    pause.set_state(
                        project, None, previous["state"], until=previous["until"], actor=actor, validate=False
                    )
            raise
    return spec


def unregister_target(path: str | Path) -> Path:
    """Remove a target repo from the registration registry (deregistration only).

    Matches the resolved path and the unresolved absolute path (a symlink left at a
    moved repo's old path), so it works after the repository or its spec file was
    deleted. Other registrations keep their order. Raises ``ValueError`` naming the
    path if it is not registered; the registry is written atomically and left intact
    on write failure.
    """
    expanded = Path(path).expanduser()
    root = expanded.resolve()
    candidates = {str(root), os.path.abspath(expanded)}
    known = [str(p) for p in registered_targets()]
    remaining = [entry for entry in known if entry not in candidates]
    if len(remaining) == len(known):
        raise ValueError(t("spec_sources.not_registered", path=root))
    _write_registry(remaining)
    return root


def search_dirs() -> list[Path]:
    """All source folders in priority order (without duplicates, also non-existent ones)."""
    env = os.environ.get(config.PROJECTS_PATH_ENV, "")
    dirs = [Path(p).expanduser() for p in env.split(os.pathsep) if p.strip()]
    dirs += [config.PROJECTS_DIR, *registered_targets(), config.BUNDLED_PROJECTS_DIR]
    seen: set[Path] = set()
    unique = []
    for d in dirs:
        key = d.resolve()
        if key not in seen:
            seen.add(key)
            unique.append(d)
    return unique


def spec_files() -> list[Path]:
    """All spec files of all sources in priority order."""
    return [f for d in search_dirs() if d.is_dir() for f in _dir_specs(d)]


def default_name(path: Path) -> str:
    """Project name without `name:` — file name (`x.fabrikant.yaml` → x), for a target-repo spec the repo folder."""
    if path.parent.name in TARGET_SPEC_DIR_NAMES:
        return path.parent.parent.name
    return path.stem.removesuffix(".fabrikant")


def _script_relative(path: Path) -> Path | None:
    """Path under the packaged scripts directory for a safe relative ``scripts/...`` reference, else None."""
    if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] != "scripts":
        return None
    rel = Path(*path.parts[1:])
    return rel if rel.parts else None


def shipped_script_path(rel: str | Path) -> Path | None:
    """Packaged copy of a ``scripts/...`` path of the running fabrikant version, or None.

    Searches :func:`fabrikant.config.shipped_scripts_dirs` in priority order (in a source checkout the
    package's canonical ``pr-status.py`` wins over the repository shim). Only safe relative script paths
    are looked up; missing or escaping paths return None."""
    script = _script_relative(Path(rel))
    if script is None:
        return None
    for directory in config.shipped_scripts_dirs():
        candidate = directory / script
        if candidate.is_file():
            return candidate
    return None


def is_shipped_script(path: str | Path) -> bool:
    """True if ``path`` is one of the packaged helper scripts of this version."""
    resolved = Path(path).resolve()
    return any(
        resolved.is_relative_to(directory.resolve())
        for directory in config.shipped_scripts_dirs()
        if directory.is_dir()
    )


def resolve_relative(raw: str | Path, spec_path: str | Path | None) -> Path:
    """Resolve a relative path (e.g. `prompt_file`).

    A ``scripts/...`` reference that names a helper shipped with the running version resolves to its
    packaged copy first, so upgrades take effect over an old same-named copy in the spec directory;
    the spec directory stays authoritative for deployment-added script names (drift is reported by
    :func:`script_drift_warnings`). Other paths and unresolved script names: relative to the spec,
    `FABRIKANT_HOME`, `FABRIKANT_DATA`, then the assets bundled in the package (`prompts/relay/…`).
    Absolute paths stay unchanged. If no candidate exists, the FABRIKANT_HOME path is returned
    (error message as before)."""
    p = Path(raw)
    if p.is_absolute():
        return p
    if (shipped := shipped_script_path(p)) is not None:
        return shipped
    candidates = [config.FABRIKANT_HOME / p, config.DATA_DIR / p, config.PACKAGE_DIR / p]
    if spec_path:
        candidates.insert(0, Path(spec_path).parent / p)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return config.FABRIKANT_HOME / p


@dataclass(frozen=True)
class ScriptRewrite:
    """One ``scripts/...`` reference that was replaced by a trusted absolute path.

    ``worktree``/``worktree_differs`` describe a same-named file in the step's worktree: it was
    *not* run (the trusted copy wins on the host), and its content differs from the trusted copy.
    """

    written: str
    resolved: str
    worktree: str | None = None
    worktree_differs: bool = False


@dataclass(frozen=True)
class ScriptResolution:
    """Result of resolving script references: the rewritten command and what changed."""

    command: str
    rewrites: tuple[ScriptRewrite, ...] = ()


def _content_differs(first: Path, second: Path) -> bool:
    """True if both files are readable and their bytes differ (unreadable: cannot claim a difference)."""
    try:
        return first.read_bytes() != second.read_bytes()
    except OSError:
        return False


_SHIM_MARKER = "Compatibility shim: the helper lives in the package"
_SHIM_RUNNER = 'runpy.run_path(str(PACKAGED_SCRIPT), run_name="__main__")'
_SHIM_IMPORT_MODULES = frozenset({"os", "runpy", "sys"})
_SHIM_ASSIGNMENTS = frozenset({"CHECKOUT", "PACKAGED_SCRIPT", "MIN_PYTHON", "EX_CONFIG"})
_SHIM_FUNCTIONS = frozenset({"checkout_python", "main"})
_MAIN_GUARD_DUMP = ast.dump(ast.parse('if __name__ == "__main__":\n    main(sys.argv[1:])\n').body[0])
_RUNNER_DUMP = ast.dump(ast.parse(_SHIM_RUNNER, mode="eval").body)


def _shim_locator(rel: str) -> str:
    """The ``PACKAGED_SCRIPT`` assignment a repository compatibility shim has for packaged path ``rel``."""
    target = " / ".join(f'"{part}"' for part in Path(rel).parts)
    return f'PACKAGED_SCRIPT = CHECKOUT / "src" / "fabrikant" / "scripts" / {target}'


def _is_shim_shape(tree: ast.Module) -> bool:
    """True if the module's top level is only the compatibility shim's own code, no appended extras."""
    seen_assignments: set[str] = set()
    seen_functions: set[str] = set()
    seen_main_guard = False
    for index, stmt in enumerate(tree.body):
        if (
            index == 0
            and isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        if isinstance(stmt, ast.Import):
            if not all(alias.name in _SHIM_IMPORT_MODULES and alias.asname is None for alias in stmt.names):
                return False
            continue
        if isinstance(stmt, ast.ImportFrom):
            names = [(alias.name, alias.asname) for alias in stmt.names]
            if stmt.level != 0 or stmt.module != "pathlib" or names != [("Path", None)]:
                return False
            continue
        if isinstance(stmt, ast.Assign):
            if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                return False
            name = stmt.targets[0].id
            if name not in _SHIM_ASSIGNMENTS or name in seen_assignments:
                return False
            seen_assignments.add(name)
            continue
        if isinstance(stmt, ast.FunctionDef):
            if stmt.name not in _SHIM_FUNCTIONS or stmt.name in seen_functions or stmt.decorator_list:
                return False
            seen_functions.add(stmt.name)
            continue
        if isinstance(stmt, ast.If):
            if seen_main_guard or ast.dump(stmt) != _MAIN_GUARD_DUMP:
                return False
            seen_main_guard = True
            continue
        if isinstance(stmt, ast.Expr) and ast.dump(stmt.value) == _RUNNER_DUMP:
            continue
        return False
    return True


def _is_packaged_shim(local: Path, rel: str) -> bool:
    """True if ``local`` is the repository's compatibility shim that runs packaged ``rel``.

    Parses the module and checks the effective ``PACKAGED_SCRIPT`` assignment and runpy call
    rather than matching substrings (a commented-out old locator or appended code does not
    qualify). A real local copy that differs from both the packaged script and the shim stays
    reported."""
    try:
        source = local.read_text(encoding="utf-8")
        tree = ast.parse(source)
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        return False
    if _SHIM_MARKER not in (ast.get_docstring(tree) or ""):
        return False
    if not _is_shim_shape(tree):
        return False
    expected_value = ast.parse(_shim_locator(rel)).body[0]
    assert isinstance(expected_value, ast.Assign)
    assignments = [
        stmt
        for stmt in tree.body
        if isinstance(stmt, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "PACKAGED_SCRIPT" for target in stmt.targets)
    ]
    if len(assignments) != 1 or ast.dump(assignments[0].value) != ast.dump(expected_value.value):
        return False
    stores = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == "PACKAGED_SCRIPT"
    ]
    if len(stores) != 1:
        return False
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and ast.dump(node) == _RUNNER_DUMP]
    return len(calls) == 1


def _packaged_scripts() -> dict[str, Path]:
    """Relative paths (``scripts/<name>``) of the packaged helpers → their source file, packaged copies winning."""
    packaged: dict[str, Path] = {}
    for directory in config.shipped_scripts_dirs():
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or path.suffix == ".pyc" or "__pycache__" in path.parts:
                continue
            packaged.setdefault(path.relative_to(directory).as_posix(), path)
    return packaged


_warned_tool_script_drift: set[str] = set()


def script_drift_warnings(spec_path: str | Path) -> list[str]:
    """Warnings for local helper scripts that differ from the packaged copy of this version.

    Checks the spec directory's ``scripts/`` plus the installation's ``FABRIKANT_HOME/scripts`` and
    ``FABRIKANT_DATA/scripts``, because a packaged helper wins over same-named files there too
    (:func:`resolve_relative`). Installation-level copies are reported once per process. Only
    same-named packaged scripts are compared: a deployment's own script (a name not shipped with
    fabrikant) is intentional and never reported; shipped script directories themselves are skipped
    (a source checkout's repository ``scripts/`` lives under ``FABRIKANT_HOME``). A local compatibility
    shim that locates and runs the same packaged helper is treated as up to date, so a synced repository
    ``scripts/`` does not warn permanently (ADR 0107). The warning names the local file and packaged
    source so the operator can update or remove the stale copy. An unreadable file is not claimed to
    differ."""
    packaged_scripts = _packaged_scripts()
    local_dirs = (
        (Path(spec_path).parent / "scripts", False),
        (config.FABRIKANT_HOME / "scripts", True),
        (config.DATA_DIR / "scripts", True),
    )
    warnings: list[str] = []
    seen_dirs: set[Path] = set()
    seen_files: set[Path] = set()
    for scripts_dir, once_per_process in local_dirs:
        if not scripts_dir.is_dir():
            continue
        resolved_dir = scripts_dir.resolve()
        if resolved_dir in seen_dirs:
            continue
        seen_dirs.add(resolved_dir)
        for rel, packaged in sorted(packaged_scripts.items()):
            local = scripts_dir / rel
            if not local.is_file() or is_shipped_script(local):
                continue
            resolved = local.resolve()
            if resolved in seen_files:
                continue
            if not _content_differs(packaged, local) or _is_packaged_shim(local, rel):
                continue
            if once_per_process:
                if str(resolved) in _warned_tool_script_drift:
                    continue
                _warned_tool_script_drift.add(str(resolved))
            seen_files.add(resolved)
            warnings.append(t("spec_sources.script_drift_warning", script=local, packaged=packaged))
    return warnings


def resolve_script_references(
    command: str,
    spec_path: str | Path | None,
    *,
    workdir: str | Path | None = None,
    prefer_worktree: bool = False,
    mounts: list[str] | None = None,
) -> ScriptResolution:
    """Resolve ``scripts/...`` references and report every replacement.

    Existing paths are made absolute so the shell step can retain the project's
    worktree as its working directory. Missing paths remain unchanged so the
    shell reports the same command-not-found error as before.

    ``prefer_worktree`` is for sandboxed steps without a token: a script that exists under
    ``workdir`` then stays relative, so the container runs the worktree's own copy (an absolute
    path into the spec's checkout does not exist there). On the host it stays ``False``: the
    trusted spec-directory helper must win, otherwise a PR could ship a same-named script that
    runs on the host with the step's tokens. With ``workdir`` set, each rewrite checks whether the
    worktree ships a same-named file with different content (reported for a warning).
    """

    rewrites: list[ScriptRewrite] = []

    def replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        rel = raw.removeprefix("./")
        if ".." in Path(rel).parts:  # would leave scripts/ (e.g. `scripts/../fabrikant.env`)
            return raw
        worktree_copy = Path(workdir) / rel if workdir is not None else None
        if prefer_worktree and worktree_copy is not None and worktree_copy.is_file():
            return raw
        path = resolve_relative(rel, spec_path)
        if not path.is_file():
            return raw
        if mounts is not None:
            mounts.append(str(path))
        differs = worktree_copy is not None and worktree_copy.is_file() and _content_differs(path, worktree_copy)
        rewrites.append(
            ScriptRewrite(
                written=raw,
                resolved=str(path),
                worktree=str(worktree_copy) if differs else None,
                worktree_differs=differs,
            )
        )
        return str(path)

    resolved = _SCRIPT_PATH_RE.sub(replace, command)
    return ScriptResolution(command=resolved, rewrites=tuple(rewrites))


def resolve_script_paths(
    command: str,
    spec_path: str | Path | None,
    workdir: str | Path | None = None,
    mounts: list[str] | None = None,
) -> str:
    """Rewrite ``scripts/...`` references (see :func:`resolve_script_references`).

    Compatibility wrapper: a ``workdir`` means the worktree-first mode of sandboxed steps.
    """
    return resolve_script_references(
        command, spec_path, workdir=workdir, prefer_worktree=workdir is not None, mounts=mounts
    ).command


def helper_rel_candidates(raw: str) -> list[str]:
    """Relative paths an explicit ``helpers:`` entry may name, in resolution order.

    ``scripts/x.py`` is used as written, a bare filename (``x.py``) names the spec's
    ``scripts/x.py`` companion like a ``scripts/...`` command reference; only an explicit
    relative root path (``./x.py``) resolves at the spec root. Absolute paths and paths with
    ``..`` have no candidates: they can never select a mount.
    """
    text = str(raw)
    explicit_root = text.startswith("./")
    rel = text.removeprefix("./")
    if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
        return []
    if rel == "scripts" or "/" in rel:
        return [rel]
    if explicit_root:
        return [rel]
    return [f"scripts/{rel}"]


def resolve_helper_paths(
    helpers: list[str] | tuple[str, ...],
    spec_path: str | Path | None,
    *,
    workdir: str | Path | None = None,
    prefer_worktree: bool = False,
) -> list[str]:
    """Mounted host paths for a sandboxed step's explicit ``helpers:`` entries.

    Same trust rules as script references in ``cmd``: the spec directory's copies are mounted
    when a ``cmd`` script runs from the spec copy. ``prefer_worktree`` marks a worktree-first
    step whose ``cmd`` scripts all run from the worktree clone (none was rewritten to the spec
    copy): the clone already carries worktree files and a spec helper would not sit next to a
    worktree-running script, so nothing is mounted. Missing, absolute and ``..`` paths are
    skipped silently (the runtime reports the missing script as before).
    """
    if prefer_worktree:
        return []
    resolved_paths: list[str] = []
    for raw in helpers:
        for rel in helper_rel_candidates(str(raw)):
            path = resolve_relative(rel, spec_path)
            if path.is_file():
                resolved_paths.append(str(path))
                break
    return resolved_paths
