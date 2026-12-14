"""Spec snapshot per run (ADR 0075 stage 2, epic #114): the expanded spec plus every file it references.

A run orchestrator in a Kubernetes Job has no access to the server's spec directory, so at run start the
engine stores a deterministic snapshot with the run (table ``spec_snapshots`` in the run store,
:func:`fabrikant.runstore_sql.SqlRunStore.put_spec_snapshot`): the expanded spec and

- every ``prompt_file`` that resolves under the spec directory (or under ``FABRIKANT_HOME``/``FABRIKANT_DATA``
  by a relative path, ADR 0047 — stored under that relative path, so the restored spec directory resolves it
  first), and
- the whole ``scripts/`` tree of the spec directory — not only the scripts a ``cmd`` names: a shipped script
  may load a neighbour helper or a file next to itself (``Path(__file__).parent``), which a name-based
  shipment loses (PR #136).

Resolution is the spec loader's (:mod:`fabrikant.spec_sources` ``resolve_relative``), never a second resolver.
Files bundled in the package (relay prompts under ``prompts/relay/…``, packaged helper scripts) are *not*
copied: they ship with the code the orchestrator job runs. ``{fabrikant_home}/…`` and ``{fabrikant_scripts}/…``
references likewise point at installation files (mounted into step pods, stage 1) and are not snapshot content.

Limits — a referenced file that cannot be part of a snapshot is refused, never silently dropped:

- a ``prompt_file`` that does not exist (refused by :func:`snapshot_errors` in full, by ``fabrikant validate``
  and when a run builds the snapshot for the loop it runs; :func:`fabrikant.specs.load_spec` keeps the historic
  runtime failure for a missing prompt and only refuses files that exist but cannot be snapshotted);
- a ``prompt_file``/``scripts/...`` reference with ``..`` (escapes the spec directory),
- an absolute ``prompt_file`` outside the spec directory, ``FABRIKANT_HOME``/``FABRIKANT_DATA`` and the package,
- a symlink or a non-regular file, a file over :data:`MAX_FILE_BYTES`, more than :data:`MAX_FILES` files or
  over :data:`MAX_TOTAL_BYTES` in total.

Not snapshot content (documented limits): the spec's ``env_file`` (host secrets — the orchestrator's own
deployment provides it), ``scripts/...`` references that resolve nowhere (they are worktree-relative: the
target repo's own scripts, which the worktree exchange carries) and anything a shell command reads at
runtime beyond the named ``scripts/`` tree. The snapshot is taken at run start; a queued run snapshots when
it starts, a resumed run always uses its stored snapshot, never the meanwhile-changed spec (issue #67).
A run refuses only its own loop's snapshot problems (:func:`build_snapshot` with ``loop_name``): a broken
reference in another loop does not block it, and that loop's files are included only where collectable.
"""

from __future__ import annotations

import base64
import copy
import datetime
import hashlib
import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from . import config
from .i18n import t
from .spec_sources import _SCRIPT_PATH_RE, resolve_relative

SNAPSHOT_VERSION = 1
#: Name of the spec file a restored snapshot is written as (JSON — valid YAML for ``load_spec``).
SNAPSHOT_SPEC_NAME = "spec.fabrikant.yaml"
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 25 * 1024 * 1024
MAX_FILES = 500

_PROMPT_FILE_KEYS = ("prompt_file",)
_CMD_KEYS = ("cmd",)


def _walk_strings(node: Any, keys: tuple[str, ...]) -> Iterator[str]:
    """Every string value under one of ``keys`` in a nested spec (steps, verify checks, fix checks…)."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in keys and isinstance(value, str):
                yield value
            yield from _walk_strings(value, keys)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_strings(item, keys)


def _under(path: Path, root: Path) -> Path | None:
    """``path`` relative to ``root`` (both resolved), or None when outside."""
    try:
        return path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return None


def _jsonable(value: Any) -> Any:
    """A JSON-ready copy (dates/paths/sets from YAML loading become strings/lists), keys unchanged."""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_jsonable(v) for v in value), key=repr)
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    return value


def snapshot_hash(snapshot: dict) -> str:
    """SHA-256 of the canonical (sorted-keys) JSON of ``snapshot`` — identical content, identical hash."""
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class _Collector:
    """Collects snapshot files from one expanded spec; ``errors`` collects what cannot be snapshotted.

    Each error is also attributed to the loop whose reference caused it (``scoped_errors``; ``None`` =
    outside any loop — the ``scripts/`` tree, the snapshot limits), so a run can refuse only its own
    loop's problems and snapshot the rest best effort."""

    def __init__(self, spec: dict) -> None:
        self.spec = spec
        raw_path = spec.get("_path")
        self.spec_path = Path(raw_path) if raw_path else None
        self.spec_dir = self.spec_path.parent if self.spec_path else None
        self.files: dict[str, Path] = {}  # snapshot-relative posix path → source file
        self.rewrites: dict[str, str] = {}  # original prompt_file value → snapshot-relative value
        self.errors: list[str] = []
        self.scoped_errors: list[tuple[str | None, str, bool]] = []  # (loop or None, message, is-limit)
        self._errored: set[str] = set()
        self._scoped_errored: set[tuple[str | None, str, bool]] = set()
        self._scope: str | None = None  # loop currently walked (None = outside any loop)

    def _fail(self, message: str, *, limit: bool = False) -> None:
        if message not in self._errored:
            self._errored.add(message)
            self.errors.append(message)
        scoped = (self._scope, message, limit)
        if scoped not in self._scoped_errored:
            self._scoped_errored.add(scoped)
            self.scoped_errors.append(scoped)

    def _scopes(self) -> list[tuple[str | None, Any]]:
        """Walk units: each loop under its name, the rest of the spec (outside loops) under ``None``."""
        loops = self.spec.get("loops")
        if not isinstance(loops, dict):
            return [(None, self.spec)]
        scopes: list[tuple[str | None, Any]] = [(str(name), loop) for name, loop in loops.items()]
        scopes.append((None, {k: v for k, v in self.spec.items() if k != "loops"}))
        return scopes

    def _add(self, source: Path, key: str) -> None:
        """Register ``source`` under ``key`` after the snapshotability checks (symlink, regular file, size)."""
        if source.is_symlink():
            self._fail(t("spec_snapshot.symlink_refused", path=source))
            return
        if not source.is_file():
            self._fail(t("spec_snapshot.not_a_file", path=source))
            return
        size = source.stat().st_size
        if size > MAX_FILE_BYTES:
            self._fail(t("spec_snapshot.too_large", path=source, limit=MAX_FILE_BYTES))
            return
        existing = self.files.get(key)
        if existing is not None and existing != source:
            self._fail(t("spec_snapshot.key_collision", path=key))
            return
        self.files[key] = source

    def _classify(self, raw: str, resolved: Path, *, kind: str) -> str | None:
        """Snapshot key for a resolved reference, or None (bundled/not snapshot content); errors when refused.

        ``kind`` is ``"prompt"`` or ``"script"``. A missing prompt file is an error here (the full check);
        a missing ``scripts/...`` reference is worktree-relative and silently skipped (documented limit)."""
        if _under(resolved, config.PACKAGE_DIR) is not None and resolved.is_file():
            return None  # bundled with the code (relay prompts, packaged helpers) — ships with the job image
        if not resolved.is_file():
            if kind == "prompt":
                self._fail(t("spec_snapshot.missing_prompt_file", raw=raw))
            return None
        if resolved.is_symlink():
            self._fail(t("spec_snapshot.symlink_refused", path=resolved))
            return None
        if self.spec_dir is not None:
            rel = _under(resolved, self.spec_dir)
            if rel is not None:
                return rel.as_posix()
        raw_path = Path(raw)
        if raw_path.is_absolute():
            for root in (config.FABRIKANT_HOME, config.DATA_DIR):
                rel = _under(resolved, root)
                if rel is not None:
                    return rel.as_posix()
            self._fail(t("spec_snapshot.prompt_file_outside", raw=raw))
            return None
        # Relative reference resolved via FABRIKANT_HOME/DATA_DIR fallback: store under the same relative
        # path — the restored spec directory is searched first, so it resolves there.
        if ".." in raw_path.parts:
            self._fail(t("spec_snapshot.dotdot_refused", raw=raw))
            return None
        if _under(resolved, config.FABRIKANT_HOME) is not None or _under(resolved, config.DATA_DIR) is not None:
            return raw_path.as_posix()
        self._fail(t("spec_snapshot.prompt_file_outside", raw=raw))
        return None

    def _prompt_files(self) -> None:
        for scope, node in self._scopes():
            self._scope = scope
            for raw in _walk_strings(node, _PROMPT_FILE_KEYS):
                if not raw or "{" in raw:  # runtime placeholder («{prompt_file}» before substitution)
                    continue
                resolved = resolve_relative(raw, self.spec_path)
                key = self._classify(raw, resolved, kind="prompt")
                if key is not None:
                    self._add(resolved, key)
                    if raw != key:
                        self.rewrites[raw] = key

    def _script_references(self) -> None:
        for scope, node in self._scopes():
            self._scope = scope
            for cmd in _walk_strings(node, _CMD_KEYS):
                for match in _SCRIPT_PATH_RE.finditer(cmd):
                    raw = match.group(0)
                    rel = raw.removeprefix("./")
                    if ".." in Path(rel).parts:
                        self._fail(t("spec_snapshot.dotdot_refused", raw=raw))
                        continue
                    resolved = resolve_relative(rel, self.spec_path)
                    key = self._classify(rel, resolved, kind="script")
                    if key is not None:
                        self._add(resolved, key)

    def _scripts_tree(self) -> None:
        """The whole ``scripts/`` tree of the spec directory (neighbours of a shipped script included)."""
        self._scope = None  # the tree belongs to no single loop: its errors are global (best effort per run)
        if self.spec_dir is None:
            return
        tree = self.spec_dir / "scripts"
        if not tree.is_dir():
            return
        for entry in sorted(tree.rglob("*")):
            if entry.is_symlink():
                self._fail(t("spec_snapshot.symlink_refused", path=entry))
            elif entry.is_file():
                key = entry.relative_to(self.spec_dir).as_posix()
                self._add(entry, key)

    def _check_limits(self) -> None:
        self._scope = None  # the limits guard the snapshot as a whole, whoever references the files
        if len(self.files) > MAX_FILES:
            self._fail(t("spec_snapshot.too_many_files", limit=MAX_FILES), limit=True)
        total = sum(p.stat().st_size for p in self.files.values() if p.is_file())
        if total > MAX_TOTAL_BYTES:
            self._fail(t("spec_snapshot.total_too_large", limit=MAX_TOTAL_BYTES), limit=True)

    def collect(self) -> tuple[dict[str, Path], dict[str, str], list[str]]:
        """(files, prompt rewrites, errors); the missing-prompt errors are included (full check)."""
        if self.spec_dir is None:
            return {}, {}, []
        self._prompt_files()
        self._script_references()
        self._scripts_tree()
        self._check_limits()
        return dict(sorted(self.files.items())), self.rewrites, self.errors


def _structural(errors: list[str], collector: _Collector) -> list[str]:
    """The load-time subset: files that exist but cannot be snapshotted (a missing prompt keeps its
    historic runtime failure in :func:`fabrikant.specs.load_spec`; ``fabrikant validate`` and a run of
    the affected loop refuse it — see the module docstring)."""
    missing = {
        t("spec_snapshot.missing_prompt_file", raw=raw)
        for raw in _walk_strings(collector.spec, _PROMPT_FILE_KEYS)
        if raw and "{" not in raw
    }
    return [e for e in errors if e not in missing]


def snapshot_errors(spec: dict) -> list[str]:
    """Every reason a file referenced by ``spec`` cannot be part of its snapshot (``[]`` = fine).

    A spec without ``_path`` (built in memory by unit tests) resolves nothing spec-relative → no errors."""
    _, _, errors = _Collector(spec).collect()
    return errors


def load_snapshot_errors(spec: dict) -> list[str]:
    """The :func:`fabrikant.specs.load_spec` subset of :func:`snapshot_errors` (existing-but-refused files)."""
    collector = _Collector(spec)
    collector.collect()
    return _structural(collector.errors, collector) if collector.spec_dir is not None else []


def build_snapshot(spec: dict, *, loop_name: str | None = None) -> dict:
    """The deterministic snapshot of an expanded ``spec``: ``{version, spec, files[, hash]}``.

    ``files`` is a list of ``{path, sha256, content (base64), executable}`` sorted by path; the stored
    ``spec`` is the expanded spec without ``_``-prefixed bookkeeping keys, with absolute ``prompt_file``
    values rewritten to their snapshot-relative path. Raises :class:`ValueError` on any file that cannot
    be part of the snapshot (see :func:`snapshot_errors`).

    With ``loop_name`` (a run of that loop), only that loop's own refusals raise — plus the snapshot-wide
    limits, which guard the snapshot as a whole: a broken reference in another loop (a missing prompt
    there) must not block this loop's run, so the rest is snapshotted best effort (files that can be
    collected are included, the uncollectable reference simply stays out)."""
    collector = _Collector(spec)
    files_by_key, rewrites, errors = collector.collect()
    if loop_name is not None:
        errors = [msg for scope, msg, is_limit in collector.scoped_errors if scope == loop_name or is_limit]
    if errors:
        raise ValueError("\n  ".join(errors))
    stored_spec = _jsonable({k: v for k, v in spec.items() if not str(k).startswith("_")})
    if rewrites:
        stored_spec = _rewrite_prompt_files(stored_spec, rewrites)
    files = []
    for key, source in files_by_key.items():
        data = source.read_bytes()
        files.append(
            {
                "path": key,
                "sha256": hashlib.sha256(data).hexdigest(),
                "content": base64.b64encode(data).decode(),
                "executable": bool(source.stat().st_mode & stat.S_IEXEC),
            }
        )
    snapshot = {"version": SNAPSHOT_VERSION, "spec": stored_spec, "files": files}
    snapshot["hash"] = snapshot_hash(snapshot)
    return snapshot


def _rewrite_prompt_files(node: Any, rewrites: dict[str, str]) -> Any:
    if isinstance(node, dict):
        return {
            k: (
                rewrites[v]
                if k in _PROMPT_FILE_KEYS and isinstance(v, str) and v in rewrites
                else _rewrite_prompt_files(v, rewrites)
            )
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_rewrite_prompt_files(v, rewrites) for v in node]
    return node


def _safe_key(raw: Any) -> str:
    """A snapshot file path: relative posix, no traversal, no absolute — anything else is refused."""
    if not isinstance(raw, str) or not raw or "\\" in raw:
        raise ValueError(t("spec_snapshot.invalid_snapshot_path", path=raw))
    parts = PurePosixPath(raw).parts
    if PurePosixPath(raw).is_absolute() or not parts or any(part in ("..", "") for part in parts):
        raise ValueError(t("spec_snapshot.invalid_snapshot_path", path=raw))
    return PurePosixPath(*parts).as_posix()


def restore_snapshot(snapshot: dict, dest: Path) -> dict:
    """Write ``snapshot`` below ``dest`` (spec file + referenced files) and return the restored spec dict
    (expanded spec with ``_path`` at the written spec file, so spec-relative resolution finds the files).

    Refuses a snapshot whose version, file paths or content hashes do not check out — a snapshot is
    stored data, never trusted blindly (path traversal must not write outside ``dest``)."""
    if snapshot.get("version") != SNAPSHOT_VERSION:
        raise ValueError(t("spec_snapshot.unsupported_version", version=snapshot.get("version")))
    dest.mkdir(parents=True, exist_ok=True)
    for entry in snapshot.get("files") or []:
        if not isinstance(entry, dict):
            raise ValueError(t("spec_snapshot.invalid_snapshot_file", path=entry))
        key = _safe_key(entry.get("path"))
        try:
            data = base64.b64decode(entry.get("content") or "", validate=True)
        except ValueError:
            raise ValueError(t("spec_snapshot.invalid_snapshot_content", path=key)) from None
        expected = entry.get("sha256")
        if expected is not None and hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(t("spec_snapshot.hash_mismatch", path=key))
        target = dest.joinpath(*PurePosixPath(key).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        os.chmod(target, 0o755 if entry.get("executable") else 0o644)
    spec = copy.deepcopy(snapshot.get("spec") or {})
    spec_path = dest / SNAPSHOT_SPEC_NAME
    spec_path.write_text(json.dumps(spec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    spec["_path"] = str(spec_path)
    return spec
