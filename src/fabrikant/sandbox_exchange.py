"""ADR 0054 workspace exchange: bundle preparation, result validators, cleanup and merge state.

Split from :mod:`fabrikant.sandbox`, which re-exports every name here and resolves patchable
collaborators through that facade at call time. The bundle checks and their order are unchanged.

The exchange moves the worktree state in three steps:
0. Precondition: the directory must be the root of a git worktree, otherwise the bundle could
   contain a parent repo and the patch would hit wrong paths.
1. In: fabrikant writes the worktree state (HEAD + uncommitted + untracked changes, without
   ignored files) as a temporary commit via its own index — index, HEAD and files stay unchanged
   — and as a git bundle in a private temp dir, mounted read-only as ``/in/base.bundle``.
2. In the container: the entrypoint clones the bundle to ``/work/repo``; the agent works with its
   own full git. Then staging/commit/bundle writes ``/out/result.bundle``. Git output goes to
   stderr because stdout belongs to the agent (prompt via stdin, answer via stdout as without the
   sandbox). The host worktree is never mounted; only ``/out`` is a writable mount.
3. Back: the container is stopped before the host reads the result. The result is accepted only
   after checks: regular file (not a symlink), fetch with fsck, descent from the base commit or
   a caller-named anchor, no ``.git`` path component, no symlinks or gitlinks, bundle and patch
   size limits. The diff is computed on the host and applied via ``git apply`` without external
   diff drivers/textconv; the worktree looks as after an agent on the host that did not commit,
   except that published merges in the result are kept as pending merge state (``MERGE_HEAD``,
   #832) for the next host commit.
   The result is also taken over on exit != 0 (changes of a failed agent stay in place); a
   rejected or missing result makes the step fail. Pushing from the container is not intended
   and not required by the exchange, but not prevented if the step has a token and egress.

Shallow bundle (#148): the state travels as a parentless commit, or above one parentless
merge-base boundary when extra refs (e.g. ``origin/main``) are bundled, so merge-base and
three-dot diffs work in the container, while the history below the boundary (deleted files,
old secrets) stays on the host. Commits above the boundary travel with their full trees; a ref
without a visible merge-base travels as one parentless commit of its tree. The exchange checks
still hold: the result descends from the shallow base and the host has the commit.

``CARRY_DIRS`` is the exception to "ignored files stay out": locally ignored directories such as
``HARNESS_DIR`` travel into the container and back. Staging runs in three steps identically on
the host and in the container: everything per the repo's rules, carry directories removed from
the index again, then force-add their files filtered only by ``HARNESS_LOCAL_FILE``. The private
``HARNESS_PRIVATE_DIR`` never reaches the agent and paths under it are rejected.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from .gitops import stage as gitstage
from .i18n import t
from .sandbox_config import (
    _ENTRYPOINT_GIT,
    _REMOTE_REFS,
    AGENT_MARKER_VAR,
    CARRY_DIRS,
    DOCKER_GH_BIN_DIR,
    DOCKER_GH_WRAPPER,
    ENTRYPOINT_PID_NAME,
    EX_EXCHANGE,
    IN_BUNDLE,
    OUT_DIR,
    SandboxError,
)


def _s() -> ModuleType:
    """The :mod:`fabrikant.sandbox` facade, resolved lazily (tests patch ``sandbox.*``)."""
    from . import sandbox

    return sandbox


log = logging.getLogger("fabrikant.sandbox")


def entrypoint_script(
    work_dir: str | None = None, in_bundle: str = IN_BUNDLE, out_dir: str = OUT_DIR, carry: tuple[str, ...] = CARRY_DIRS
) -> str:
    """Entrypoint in the container (POSIX sh, needs git in the image): $1 = base ref in the bundle,
    followed by the agent command. git output goes to stderr — stdout belongs to the agent
    (the backend parses it). Exit: that of the agent; if only the exchange fails, EX_EXCHANGE.
    Staging works like on the host (`_worktree_commit`): everything except `carry` per the rules of the
    repo, `carry` only per `HARNESS_LOCAL_FILE`. Paths are parameters so tests can run the script
    without Docker."""
    work_dir = _s().WORK_DIR if work_dir is None else work_dir
    dirs = " ".join(shlex.quote(d) for d in carry)
    unstage, listing, force_add = (shlex.join(c) for c in (_s()._UNSTAGE_CARRY, _s()._LIST_CARRY, _s()._FORCE_ADD))
    return f"""\
set -u
ref="$1"; shift
if [ -x {DOCKER_GH_WRAPPER} ]; then PATH={DOCKER_GH_BIN_DIR}:$PATH; export PATH; fi
mkdir -p {work_dir}/repo && cd {work_dir}/repo || exit {EX_EXCHANGE}
{{ git init -q && {_ENTRYPOINT_GIT} fetch -q --no-tags {in_bundle} "+$ref:refs/heads/fabrikant-base" \\
  && {_ENTRYPOINT_GIT} checkout -q -b work fabrikant-base; }} >&2 || exit {EX_EXCHANGE}
refs=$(git bundle list-heads {in_bundle}) || exit {EX_EXCHANGE}
if printf '%s\n' "$refs" | grep -q ' {_REMOTE_REFS}'; then
  {_ENTRYPOINT_GIT} fetch -q --no-tags {in_bundle} "+{_REMOTE_REFS}*:{_REMOTE_REFS}*" >&2 || exit {EX_EXCHANGE}
fi
stage_all() {{
  spec=$(mktemp) || return 1
  git status --porcelain -z --untracked-files=all | tr '\\0' '\\n' | while IFS= read -r entry; do
    case "$entry" in
      '?? '*/)
        dir=${{entry#?? }}
        dir=${{dir%/}}
        if ! git -C "$dir" rev-parse -q --verify 'HEAD^{{commit}}' >/dev/null 2>&1; then
          printf 'fabrikant-sandbox: skipping nested git repository without commits: %s (its files are not carried over)\\n' "$dir" >&2
          [ -s "$spec" ] || printf ':(top)\\0' > "$spec"
          printf ':(top,exclude,literal)%s\\0' "$dir" >> "$spec"
        fi
        ;;
    esac
  done
  if [ -s "$spec" ]; then
    GIT_LITERAL_PATHSPECS=0 git add -A --pathspec-from-file="$spec" --pathspec-file-nul
  else
    git add -A
  fi
  status=$?
  rm -f "$spec"
  return $status
}}
stage_carry() {{
  raw=$(mktemp) || return 1
  git {listing} {dirs} >"$raw" || {{ rm -f "$raw"; return 1; }}
  tr '\\0' '\\n' <"$raw" | {{ grep -v '/$' || true; }} | tr '\\n' '\\0' >"$carried"
  status=$?
  rm -f "$raw"
  return $status
}}
agent_pid=""
stop_requested=0
nonce=$(od -An -N8 -tx1 /dev/urandom 2>/dev/null | tr -d ' \\n')
[ -n "$nonce" ] || nonce="$$-$(date +%s)"
agent_marker="{AGENT_MARKER_VAR}=$nonce"
agent_pid_running() {{
  [ -n "$agent_pid" ] || return 1
  [ -r "/proc/$agent_pid/status" ] || return 1
  while read -r key state rest; do
    [ "$key" = "State:" ] || continue
    case "$state" in
      Z|X) return 1 ;;
      *) return 0 ;;
    esac
  done <"/proc/$agent_pid/status" 2>/dev/null
  return 1
}}
agent_pids() {{
  # Between fork and exec the agent child does not yet carry the marker in its environ.
  agent_pid_running && printf '%s\\n' "$agent_pid"
  for proc in /proc/[0-9]*; do
    [ -r "$proc/environ" ] || continue
    if tr '\\0' '\\n' <"$proc/environ" 2>/dev/null | grep -Fqx "$agent_marker"; then
      printf '%s\\n' "${{proc#/proc/}}"
    fi
  done
}}
stop_agent() {{
  stop_requested=1
  pids=$(agent_pids)
  [ -n "$pids" ] || return 0
  kill -TERM $pids 2>/dev/null || true
  i=0
  while [ "$i" -lt 10 ]; do
    sleep 0.1
    pids=$(agent_pids)
    [ -z "$pids" ] && return 0
    i=$((i+1))
  done
  while [ "$i" -lt 30 ]; do
    pids=$(agent_pids)
    [ -z "$pids" ] && return 0
    kill -KILL $pids 2>/dev/null || true
    sleep 0.1
    i=$((i+1))
  done
}}
trap 'stop_agent' TERM INT
printf '%s\n' "$$" > {out_dir}/{ENTRYPOINT_PID_NAME} || true
exec 3<&0
# A non-interactive shell starts background commands with SIGINT/SIGQUIT ignored. GNU env can restore
# both before replacing itself with the command (same PID); custom images without the option start it raw.
if env --default-signal=INT,QUIT true 2>/dev/null; then
  {AGENT_MARKER_VAR}="$nonce" env --default-signal=INT,QUIT "$@" <&3 &
else
  {AGENT_MARKER_VAR}="$nonce" "$@" <&3 &
fi
agent_pid=$!
if [ "$stop_requested" = 1 ]; then stop_agent; fi
exec 3<&-
wait "$agent_pid"; rc=$?
if [ "$stop_requested" = 1 ]; then
  wait "$agent_pid" 2>/dev/null || true
fi
commit_failed=0
export_result() {{
  {{ stage_all && git {unstage} {dirs} \\
    && carried=$(mktemp) && stage_carry \\
    && {{ [ ! -s "$carried" ] || GIT_LITERAL_PATHSPECS=1 git {force_add} <"$carried"; }} && rm -f "$carried" \\
    && {_ENTRYPOINT_GIT} \\
      commit -q --no-verify --allow-empty -m "fabrikant-sandbox: result"; }} >&2 || commit_failed=1
  git bundle create -q {out_dir}/{_s().RESULT_BUNDLE_NAME} fabrikant-base..HEAD
}}
export_result >&2 || {{ [ "$rc" -ne 0 ] || rc={EX_EXCHANGE}; }}
[ "$commit_failed" = 0 ] || [ "$rc" -ne 0 ] || rc={EX_EXCHANGE}
exit "$rc"
"""


@dataclass(frozen=True)
class Exchange:
    """Exchange of an agent run: temporary directory (bundles), base commit, host refs."""

    tmpdir: Path
    base: str  # Commit the container gets as its base — the worktree state above the shallow boundary (#148)
    ref: str  # Host ref to `base` (bundle ref, in the container the base ref)
    session_id: str = ""  # to stop the execution (runtime `stop`) before reading in the result
    anchors: tuple[str, ...] = ()  # further commits the result may descend from (#581, `_result_history_is_sound`)
    rebuilt: tuple[tuple[str, str], ...] = ()  # (rebuilt tip in the bundle, host commit it stands for) per extra ref

    @property
    def in_bundle(self) -> Path:
        return self.tmpdir / "base.bundle"

    @property
    def out_dir(self) -> Path:
        return self.tmpdir / "out"

    @property
    def result_bundle(self) -> Path:
        return self.out_dir / _s().RESULT_BUNDLE_NAME

    @property
    def result_ref(self) -> str:
        return f"{self.ref}-result"


def _run_git(
    workdir: str, *args: str, env: Mapping[str, str] | None = None, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """git in the host worktree, unchecked; repository hooks off (:func:`~fabrikant.gitops.env.hardened_git_env`)."""
    return subprocess.run(
        ["git", *_s()._GIT_QUIET_CONFIG, *args],
        cwd=workdir,
        env=_s().hardened_git_env({**os.environ, **(env or {})}),
        input=stdin,
        capture_output=True,
        check=False,
    )


def _git(
    workdir: str, *args: str, env: Mapping[str, str] | None = None, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """git in the host worktree; error → SandboxError with stderr."""
    p = _s()._run_git(workdir, *args, env=env, stdin=stdin)
    if p.returncode != 0:
        err = p.stderr.decode(errors="replace").strip()
        raise _s().SandboxError(f"git {args[0]} failed (exit {p.returncode}): {err}")
    return p


def init_scratch_repo(path: str) -> None:
    """Make the empty directory ``path`` a git worktree with one empty commit: the least the exchange
    needs, for a call that carries no repository content (CLI LLM calls).

    Raises:
        SandboxError: git failed."""
    _s()._git(path, "init", "-q")
    commit = ("commit", "-q", "--no-verify", "--allow-empty", "--no-gpg-sign", "-m", "fabrikant-sandbox: scratch")
    _s()._git(path, *commit, env=_s()._GIT_IDENTITY)


def _enclosing_worktree(directory: str) -> str | None:
    """Root of the git worktree containing `directory` (a resolved path); None outside any."""
    while True:
        if os.path.lexists(os.path.join(directory, ".git")):
            return directory
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent


def reject_escaping_symlinks(workdir: str) -> None:
    """A symlink inside a git worktree must not lead the exchange out of it.

    Repository content (committed or created by an agent) decides where such a link points, so
    following it would bundle another host repository and apply the result there. Links outside
    any worktree are the operator's own layout. The path is walked as the kernel resolves it.

    Raises:
        SandboxError: a component of `workdir` is a link that leaves its worktree."""
    current = os.path.sep
    for part in os.path.join(os.getcwd(), workdir).split(os.path.sep):
        if part in ("", "."):
            continue
        if part == "..":
            current = os.path.dirname(current)
            continue
        step = os.path.join(current, part)
        if not os.path.islink(step):
            current = step
            continue
        target = os.path.realpath(step)
        top = _s()._enclosing_worktree(current)
        if top is not None and os.path.commonpath((top, target)) != top:
            raise _s().SandboxError(t("sandbox.workdir_symlink_leaves_worktree", link=step, top=top))
        current = target


def worktree_root(workdir: str) -> str:
    """Root of the git worktree that contains ``workdir``.

    Raises:
        SandboxError: ``workdir`` is not inside a git worktree."""
    return _s()._git(workdir, "rev-parse", "--show-toplevel").stdout.decode().strip()


def _require_worktree_root(workdir: str) -> None:
    """`workdir` must be the root of a git worktree. In a subdirectory the
    bundle would contain the whole repo and the root-relative patch would be applied in the wrong place."""
    top = _s().worktree_root(workdir)
    if os.path.realpath(top) != os.path.realpath(workdir):
        raise _s().SandboxError(t("sandbox.sandbox_needs_the_worktree_root", top=top, workdir=workdir))


def _carry_files(workdir: str, carry: tuple[str, ...], env: Mapping[str, str] | None = None) -> list[str]:
    """Untracked files in `carry`, filtered only by `HARNESS_LOCAL_FILE` (not by the
    repo's ignore rules); embedded repos (`path/`) stay outside."""
    out = _s()._git(workdir, *_s()._LIST_CARRY, *carry, env=env)
    return [p for p in out.stdout.decode(errors="surrogateescape").split("\0") if p and not p.endswith("/")]


def _worktree_commit(workdir: str, tmpdir: Path, carry: tuple[str, ...] = CARRY_DIRS) -> str:
    """Commit of the current worktree state (HEAD + changes + untracked, without ignored —
    except the files in `carry`, see module docstring).

    Clean worktree → HEAD itself. Otherwise a temporary commit via its own index
    (`GIT_INDEX_FILE`): index, HEAD and files of the worktree stay unchanged."""
    head = _s()._git(workdir, "rev-parse", "HEAD").stdout.decode().strip()
    carried = _s()._carry_files(workdir, carry)
    if not carried and not _s()._git(workdir, "status", "--porcelain", "--untracked-files=all").stdout.strip():
        return head
    index_env = {"GIT_INDEX_FILE": str(tmpdir / "index"), **_s()._GIT_IDENTITY}
    _s()._git(workdir, "read-tree", "HEAD", env=index_env)
    plan = gitstage.add_all_plan(workdir)
    for path in plan.skipped:
        _s().log.warning(t("gitstage.nested_repo_skipped", path=path))
    _s()._git(workdir, *plan.args, env={**index_env, **plan.env})
    _s()._git(workdir, *_s()._UNSTAGE_CARRY, *carry, env=index_env)
    if carried := _s()._carry_files(workdir, carry, env=index_env):
        listing = "\0".join(carried).encode(errors="surrogateescape")
        _s()._git(workdir, *_s()._FORCE_ADD, env={**index_env, "GIT_LITERAL_PATHSPECS": "1"}, stdin=listing)
    tree = _s()._git(workdir, "write-tree", env=index_env).stdout.decode().strip()
    msg = "fabrikant-sandbox: worktree state before the agent step"
    return _s()._git(workdir, "commit-tree", tree, "-p", head, "-m", msg, env=index_env).stdout.decode().strip()


def _shallow_base(workdir: str, state: str) -> str:
    """The worktree state as one parentless commit (#148): the bundle carries the state's tree —
    not the repository history behind it, so deleted files and old secrets stay on the host. The
    exchange checks still hold: the container's result descends from this commit, and the host
    has the commit (its tree equals the state's, so the applied diff is the step's change)."""
    tree = _s()._git(workdir, "rev-parse", "-q", "--verify", f"{state}^{{tree}}").stdout.decode().strip()
    msg = "fabrikant-sandbox: worktree state before the agent step (shallow base)"
    return _s()._git(workdir, "commit-tree", tree, "-m", msg, env=_s()._GIT_IDENTITY).stdout.decode().strip()


def _ref_snapshot(workdir: str, tip: str) -> str:
    """An extra ref without a visible merge-base (unrelated history, or a shallow clone that cuts it off) as
    one parentless commit of its tree: its history stays on the host, and a bundle of it would not be
    readable anyway when the clone lacks the commits below the cut."""
    tree = _s()._git(workdir, "rev-parse", "-q", "--verify", f"{tip}^{{tree}}").stdout.decode().strip()
    msg = "fabrikant-sandbox: remote branch without its history (no merge-base with the worktree state)"
    return _s()._git(workdir, "commit-tree", tree, "-m", msg, env=_s()._GIT_IDENTITY).stdout.decode().strip()


def _boundary_commit(workdir: str, merge_base: str) -> str:
    """The graft boundary of a shallow exchange (#148): the merge-base tree as one parentless
    commit. The history below it stays on the host; the grafted history above meets it in the
    container, so merge-base and three-dot diffs against the extra refs keep working there."""
    tree = _s()._git(workdir, "rev-parse", "-q", "--verify", f"{merge_base}^{{tree}}").stdout.decode().strip()
    msg = "fabrikant-sandbox: shallow exchange boundary (merge-base tree)"
    return _s()._git(workdir, "commit-tree", tree, "-m", msg, env=_s()._GIT_IDENTITY).stdout.decode().strip()


_IDENT_KINDS = ("author", "committer")
# Characters Git strips from names and emails; a value made only of these is refused.
_IDENT_CRUD = frozenset(".,:;<>\"\\'")
# Git's fsck: no zero padding (except "0"), no negative or overflowing timestamps.
_IDENT_DATE_RE = re.compile(r"(?:0|[1-9][0-9]{0,17}) [+-][0-9]{4}")


def _sandbox_date(workdir: str, kind: str) -> str:
    """Current date and timezone Git would give the sandbox identity for ``kind``."""
    out = _s()._git(workdir, "var", f"GIT_{kind.upper()}_IDENT", env=_s()._GIT_IDENTITY)
    _, date, tz = out.stdout.decode(errors="surrogateescape").strip().rsplit(" ", 2)
    return f"{date} {tz}"


def _identity_line(workdir: str, kind: str, value: str) -> bytes:
    """One ``author``/``committer`` header line for a rebuilt commit.

    A part that cannot be read or that Git refuses (empty/disallowed name or email, bad date)
    falls back to the sandbox identity — or the current time for a date. Names keep their
    original bytes (``surrogateescape``), which Git would otherwise re-encode."""
    try:  # "Name <email> <epoch> <tz>"
        who, date, tz = value.rsplit(" ", 2)
        date_tz = f"{date} {tz}"
    except ValueError:
        who, date_tz = "", ""
    name, sep, email = who.rpartition(" <")
    if not sep or not email.endswith(">"):
        name, email = "", ""
    else:
        email = email[:-1]
    name, email = (re.sub(r"[<>]", "", part).strip() for part in (name, email))
    sandbox = _s()._GIT_IDENTITY
    if not any(not ch.isspace() and ch not in _IDENT_CRUD for ch in name):
        name = sandbox[f"GIT_{kind.upper()}_NAME"]
    if not any(not ch.isspace() and ch not in _IDENT_CRUD for ch in email):
        email = sandbox[f"GIT_{kind.upper()}_EMAIL"]
    if not _IDENT_DATE_RE.fullmatch(date_tz):
        date_tz = _sandbox_date(workdir, kind)
    return f"{kind} {name} <{email}> {date_tz}\n".encode("utf-8", errors="surrogateescape")


def _rebuild_chain(workdir: str, commits: str, boundary: str) -> str:
    """Rebuild `commits` (a `git rev-list --reverse --topo-order` list) onto `boundary` (#148).

    Every commit keeps its tree, message and author/committer; a parent inside the rebuilt set
    becomes its rebuilt commit, a parent below the cut becomes `boundary`. Returns the rebuilt tip
    (the last listed commit) — or `boundary` itself when the list is empty."""
    rebuilt: dict[str, str] = {}
    tip = boundary
    for commit in commits.split():
        raw = _s()._git(workdir, "cat-file", "commit", commit).stdout.decode(errors="surrogateescape")
        headers, _, message = raw.partition("\n\n")
        tree, parents, encoding = "", [], ""
        identities: dict[str, str] = {}
        for line in headers.split("\n"):
            key, _, value = line.partition(" ")
            if key == "tree":
                tree = value
            elif key == "parent":
                parents.append(value)
            elif key in _IDENT_KINDS:
                identities[key] = value
            elif key == "encoding":
                encoding = value
            # gpgsig lines and their indented continuations are dropped: a rebuilt commit cannot
            # keep a valid signature.
        parts = [f"tree {tree}\n".encode()]
        for parent in dict.fromkeys(rebuilt.get(p, boundary) for p in parents):
            parts.append(f"parent {parent}\n".encode())
        parts += [_identity_line(workdir, kind, identities.get(kind, "")) for kind in _IDENT_KINDS]
        if encoding:
            parts.append(f"encoding {encoding}\n".encode("utf-8", errors="surrogateescape"))
        parts.append(b"\n")
        parts.append(message.encode("utf-8", errors="surrogateescape"))
        # `hash-object` instead of `commit-tree`: commit-tree re-encodes non-UTF-8 identities.
        rebuilt[commit] = tip = (
            _s()
            ._git(workdir, "hash-object", "-t", "commit", "-w", "--stdin", stdin=b"".join(parts))
            .stdout.decode()
            .strip()
        )
    return tip


def _graft(workdir: str, state: str, extra_refs: tuple[str, ...]) -> tuple[str, list[tuple[str, str, str]]]:
    """The base commit and the rebuilt extra refs of a shallow exchange (#148).

    With extra refs (the diff base of the step's scripts) the state stays connected to the real
    history down to its merge-base with them: base and refs are rebuilt (tree, message, author
    kept) above one parentless boundary commit — the merge-base tree — so `git merge-base <ref>
    HEAD` and `git diff <ref>...HEAD` work in the container while the history below the boundary
    stays on the host. A ref without a visible merge-base cannot be grafted; it becomes one
    parentless commit of its tree (`_ref_snapshot`).

    Returns: (base commit, [(ref name, rebuilt tip, host commit), ...] for every extra ref)."""
    if not extra_refs:
        return _s()._shallow_base(workdir, state), []
    merge_bases: dict[str, tuple[str, str]] = {}  # ref -> (host commit, merge-base with the state)
    snapshots: list[tuple[str, str, str]] = []
    for ref in extra_refs:
        # Pinned once: another run may fetch in the same repository and move the ref meanwhile.
        tip = _s()._git(workdir, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.decode().strip()
        p = _s()._run_git(workdir, "merge-base", tip, state)
        if p.returncode == 0 and (sha := p.stdout.decode().split()):
            merge_bases[ref] = (tip, sha[0])
        else:
            snapshots.append((ref, _s()._ref_snapshot(workdir, tip), tip))
    if not merge_bases:
        return _s()._shallow_base(workdir, state), snapshots
    boundary_mb = next(iter(merge_bases.values()))[1]
    boundary = _s()._boundary_commit(workdir, boundary_mb)

    def chain(exclude: str, tip: str) -> str:
        return _s()._git(workdir, "rev-list", "--reverse", "--topo-order", f"{exclude}..{tip}").stdout.decode()

    base = _s()._rebuild_chain(workdir, chain(boundary_mb, state), boundary)
    grafted = [
        (ref, _s()._rebuild_chain(workdir, chain(mb, tip), boundary), tip) for ref, (tip, mb) in merge_bases.items()
    ]
    return base, grafted + snapshots


def _bundle_exchange(workdir: str, tmpdir: Path, ref: str, rebuilt: list[tuple[str, str, str]]) -> None:
    """The exchange's input bundle: the base ref plus the extra refs under their own names.

    The rebuilt refs cannot take their name in the worktree (its real refs stay untouched), so a
    temporary repo assembles the bundle: it fetches the rebuilt tips — reachable from them is only
    the grafted history — and bundles them under the names the entrypoint fetches."""
    path = str(tmpdir / "base.bundle")
    if not rebuilt:
        _s()._git(workdir, "bundle", "create", "-q", path, ref)
        return
    stage = tmpdir / "stage"
    stage.mkdir()
    _s()._git(str(stage), "init", "-q")
    specs = [f"+{ref}:{ref}", *(f"+{tip}:{name}" for name, tip, _ in rebuilt)]
    _s()._git(str(stage), "fetch", "-q", workdir, *specs)
    _s()._git(str(stage), "bundle", "create", "-q", path, ref, *(name for name, _, _ in rebuilt))


def prepare_exchange(
    session_id: str, workdir: str, extra_refs: tuple[str, ...] = (), result_refs: tuple[str, ...] = ()
) -> Exchange:
    """Provide the worktree state as a bundle for the container (before `docker run`).

    Shallow (#148): the state goes in above a parentless boundary instead of the full repository
    history — every file of the state travels, the history below the boundary (deleted files, old
    secrets) stays on the host. With `extra_refs` (the diff base of the step's scripts) the state
    stays connected to the real history down to its merge-base with them, so merge-base and
    three-dot diffs against those refs work in the container; without them the state is one
    parentless commit.

    `extra_refs`: additional `refs/remotes/...` to bundle (the container gets them under the same name).
    `result_refs`: host refs whose current commit the result may descend from instead of the base
    (#581: a step that checks out the PR branch in the container); refs unknown on the host are skipped."""
    tmpdir = Path(tempfile.mkdtemp(prefix="fabrikant-sandbox-"))  # 0700: no other host user
    ref = _s()._REF_PREFIX + _s()._SLUG_RE.sub("-", session_id)
    try:
        _s().reject_escaping_symlinks(workdir)
        _s()._require_worktree_root(workdir)
        state = _s()._worktree_commit(workdir, tmpdir)
        base, rebuilt_refs = _s()._graft(workdir, state, extra_refs)
        _s()._git(workdir, "update-ref", ref, base)
        _s()._bundle_exchange(workdir, tmpdir, ref, rebuilt_refs)
        out = tmpdir / "out"
        out.mkdir()
        out.chmod(0o777)  # NOSONAR # parent tmpdir is 0700; container user may differ from the host user
    except Exception:
        _s().discard_exchange(_s().Exchange(tmpdir, "", ref), workdir)
        raise
    anchors = _s()._resolve_anchors(workdir, result_refs)
    rebuilt = tuple((tip, commit) for _, tip, commit in rebuilt_refs)
    return _s().Exchange(tmpdir=tmpdir, base=base, ref=ref, session_id=session_id, anchors=anchors, rebuilt=rebuilt)


def _reject_unsafe_paths(paths: list[str]) -> None:
    """No path with a `.git` component (case-insensitive): git metadata is written only by the host.
    No path under the private harness directory: the agent must not forge state there."""
    for path in paths:
        if any(part.lower() == ".git" for part in path.split("/")):
            raise _s().SandboxResultRejected(t("sandbox.result_rejected_path_touches_git", path=path))
        if path.split("/", 1)[0] == _s().HARNESS_PRIVATE_DIR:
            raise _s().SandboxResultRejected(f"result rejected: path {path!r} is in the private harness directory")


def _parse_raw_diff(raw: str) -> list[tuple[str, str]]:
    """`git diff --raw -z` → [(new mode, path)]. Format per entry: `:<old> <new> <sha> <sha> <status>\0<path>\0`."""
    tokens = raw.split("\0")
    entries: list[tuple[str, str]] = []
    for meta, path in zip(tokens[0::2], tokens[1::2], strict=False):
        fields = meta.lstrip(":").split()
        if len(fields) >= 2:
            entries.append((fields[1], path))
    return entries


def _reject_unsafe_entries(entries: list[tuple[str, str]]) -> None:
    """Check paths (`.git`) and modes: symlinks point out of the worktree (later host steps
    would read host files), gitlinks are submodules — an agent result creates neither."""
    _s()._reject_unsafe_paths([path for _, path in entries])
    for mode, path in entries:
        if mode in _s()._FORBIDDEN_MODES:
            kind = "Symlink" if mode == "120000" else "Submodule"
            raise _s().SandboxResultRejected(f"result rejected: {kind} {path!r} (mode {mode})")


def _resolve_anchors(workdir: str, refs: tuple[str, ...]) -> tuple[str, ...]:
    """Commits of the host refs a result may also descend from (#581), pinned at exchange start.
    Refs the host does not know are skipped: the host can only vouch for history it has."""
    anchors = []
    for ref in refs:
        proc = _s()._run_git(workdir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if proc.returncode == 0:
            anchors.append(proc.stdout.decode().strip())
        else:
            _s().log.warning("sandbox: result anchor %r unknown on the host — ignored", ref)
    return tuple(anchors)


def _result_history_is_sound(ex: Exchange, workdir: str) -> bool:
    """Whether the fetched result descends from the base commit or (#581) from one of the
    exchange's explicitly named anchors (e.g. the PR head the step checks out in the container).

    Without anchors only the base counts. An anchor is the ref's commit at exchange start, so a
    result that rewrites it (amend, rebase) or ends on any other branch is rejected."""
    return any(
        _s()._run_git(workdir, "merge-base", "--is-ancestor", commit, ex.result_ref).returncode == 0
        for commit in (ex.base, *ex.anchors)
    )


def _is_ancestor(workdir: str, ancestor: str, descendant: str) -> bool:
    return _s()._run_git(workdir, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def _is_published(workdir: str, commit: str) -> bool:
    """Whether ``commit`` is reachable from a remote-tracking ref (published history)."""
    return not _s()._run_git(workdir, "rev-list", "-n", "1", commit, "--not", "--remotes").stdout.strip()


def _result_merge_parents(ex: Exchange, workdir: str) -> tuple[str, ...]:
    """Published commits the result merged in that the next host commit must keep as merge parents (oldest first).

    Walks the result's first-parent chain through the new commits above the exchange base and its anchors,
    collecting every published non-first parent of the merges along it. The walk stops at an ancestor of the
    base/anchors, when the chain leaves their ancestry (a checked-out branch outside it), or at a published
    commit (already on the remote). The synthetic base, unpublished parents, parents already contained in the
    host ``HEAD`` (including ``HEAD`` itself) and duplicates are dropped. The rebuilt tip of an extra ref (the
    container's ``origin/main``) counts as the host commit it stands for, also when the chain itself runs into it
    (a fast-forward, or a rebase of a branch without own commits); the walk ends there."""
    rebuilt = dict(ex.rebuilt)
    accepted = (ex.base, *ex.anchors)
    head_proc = _s()._run_git(workdir, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    head = head_proc.stdout.decode().strip() if head_proc.returncode == 0 else ""
    current = _s()._git(workdir, "rev-parse", "--verify", f"{ex.result_ref}^{{commit}}").stdout.decode().strip()
    found: list[str] = []
    seen: set[str] = set()

    def keep(parent: str) -> None:
        parent = rebuilt.get(parent, parent)
        if parent in seen or not _s()._is_published(workdir, parent):
            return
        if head and _s()._is_ancestor(workdir, parent, head):
            return
        seen.add(parent)
        found.append(parent)

    while not any(_s()._is_ancestor(workdir, current, commit) for commit in accepted):
        if current in rebuilt:
            keep(current)
            break
        if not any(_s()._is_ancestor(workdir, commit, current) for commit in accepted) or _s()._is_published(
            workdir, current
        ):
            break
        fields = _s()._git(workdir, "rev-list", "--parents", "-n", "1", current).stdout.decode().split()
        parents = fields[1:]
        for parent in parents[1:]:
            if parent != ex.base:
                keep(parent)
        if not parents:
            break
        current = parents[0]
    found.reverse()
    return tuple(found)


_MERGE_STATE_FILES = ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE")


def clear_merge_state(workdir: str | Path) -> None:
    """Remove pending merge state left by a result (``MERGE_HEAD``, ``MERGE_MSG``, ``MERGE_MODE``)."""
    git_dir = Path(_s()._git(str(workdir), "rev-parse", "--absolute-git-dir").stdout.decode().strip())
    for name in _s()._MERGE_STATE_FILES:
        (git_dir / name).unlink(missing_ok=True)


def _record_merges(workdir: str, parents: tuple[str, ...]) -> None:
    """Rewrite the host repository's merge state: ``parents`` in ``MERGE_HEAD`` (empty = clear it), no stale
    ``MERGE_MSG``/``MERGE_MODE`` so the next ``git commit`` either creates a merge of exactly these parents or an
    ordinary commit."""
    _s().clear_merge_state(workdir)
    if parents:
        git_dir = Path(_s()._git(workdir, "rev-parse", "--absolute-git-dir").stdout.decode().strip())
        (git_dir / "MERGE_HEAD").write_text("\n".join(parents) + "\n", encoding="ascii")


def _snapshot_merge_state(workdir: str) -> tuple[Path, dict[str, bytes | None]]:
    """The host's pending merge-state files before a result is taken over, for rollback."""
    git_dir = Path(_s()._git(workdir, "rev-parse", "--absolute-git-dir").stdout.decode().strip())
    return git_dir, {
        name: (git_dir / name).read_bytes() if (git_dir / name).exists() else None for name in _s()._MERGE_STATE_FILES
    }


def _restore_merge_state(git_dir: Path, state: dict[str, bytes | None]) -> None:
    """Put pending merge state back after a failed result takeover."""
    for name, content in state.items():
        path = git_dir / name
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(content)


def apply_result(ex: Exchange, workdir: str) -> bool:
    """Take over the container's result bundle into the worktree. False = no result.

    A merge in the result is kept as merge state (``MERGE_HEAD``), so the next git commit records
    the merge parents instead of squashing the merged-in commits into the run's own changes. A
    failed takeover restores the pending merge state it found (and ``git apply`` applies all or
    nothing), so the worktree stays as it was before the takeover.

    Raises:
        SandboxError: bundle invalid/not a regular file, unsafe path or the diff cannot be applied.
        SandboxResultRejected: the result failed validation (a permanent rejection when ``retryable``
            is false; a history rewrite is ``retryable``)."""
    git_dir, merge_state = _s()._snapshot_merge_state(workdir)
    try:
        _s()._record_merges(workdir, ())  # no stale merge state from a result whose merge was not committed
        bundle = ex.result_bundle
        if not os.path.lexists(bundle):
            return False
        st = os.lstat(bundle)
        if not stat.S_ISREG(st.st_mode):  # no symlink to host files
            raise _s().SandboxResultRejected(t("sandbox.result_rejected_result_bundle_is"))
        if st.st_size > _s().MAX_BUNDLE_BYTES:
            raise _s().SandboxResultRejected(
                t("sandbox.result_rejected_result_bundle_too", v1=st.st_size, v2=_s().MAX_BUNDLE_BYTES)
            )
        _s()._git(
            workdir,
            "-c",
            "fetch.fsckObjects=true",
            "-c",
            "transfer.fsckObjects=true",
            "fetch",
            "-q",
            "--no-tags",
            "--no-write-fetch-head",
            str(bundle),
            f"+HEAD:{ex.result_ref}",
        )
        if not _s()._result_history_is_sound(ex, workdir):
            raise _s().SandboxResultRejected(t("sandbox.result_rejected_does_not_descend"), retryable=True)
        diff_args = ("--no-renames", "--no-ext-diff", "--no-textconv", ex.base, ex.result_ref)
        raw = _s()._git(workdir, "diff", "--raw", "-z", *diff_args).stdout.decode(errors="surrogateescape")
        _s()._reject_unsafe_entries(_s()._parse_raw_diff(raw))
        patch = _s()._git(workdir, "diff", "--binary", *diff_args).stdout
        if len(patch) > _s().MAX_PATCH_BYTES:
            raise _s().SandboxResultRejected(
                t("sandbox.result_rejected_patch_too_large", v1=len(patch), v2=_s().MAX_PATCH_BYTES)
            )
        if patch:
            _s()._git(workdir, "apply", "--binary", "--whitespace=nowarn", "-", stdin=patch)
        _s()._record_merges(workdir, _s()._result_merge_parents(ex, workdir))
        return True
    except BaseException:
        _s()._restore_merge_state(git_dir, merge_state)
        raise


def discard_exchange(ex: Exchange, workdir: str) -> None:
    """Remove refs and temporary directory (best effort, idempotent)."""
    for ref in (ex.ref, ex.result_ref):
        _s()._run_git(workdir, "update-ref", "-d", ref)
    shutil.rmtree(ex.tmpdir, ignore_errors=True)


def stop_exchange(ex: Exchange, stop: Callable[[str], None] | None = None) -> SandboxError | None:
    """Stop the execution's runtime once its result bundle is written/copied out; the error or None.

    The sandbox side of finishing: after a timeout/kill of the client process it may keep running
    and still write to `/out` while we read. ``stop`` is the stop of the execution's own runtime;
    without it, the configured runtime's (``execution.registry``)."""
    if not ex.session_id:
        return None
    try:
        (stop or _s()._runtime().stop)(ex.session_id)
        return None
    except _s().SandboxError as e:
        return e
    except OSError as e:
        return _s().SandboxError(str(e))


def finish_host(ex: Exchange, workdir: str) -> SandboxError | None:
    """Check and apply the result bundle on the host, then drop the exchange; the error or None.

    Host side of finishing, not time-limited: once the result is being checked/applied it is not
    abandoned halfway. A failed takeover leaves the worktree as it was (:func:`apply_result`)."""
    try:
        _s().apply_result(ex, workdir)
        return None
    except _s().SandboxError as e:
        return e
    except OSError as e:
        return _s().SandboxError(str(e))
    finally:
        _s().discard_exchange(ex, workdir)


def finish_exchange(ex: Exchange, workdir: str, stop: Callable[[str], None] | None = None) -> SandboxError | None:
    """After process end: stop the execution, take over the result and clean up.

    The error (typed, see ``SandboxResultRejected``) or None. The runtime is stopped before the
    host checks and applies the result; a result rejected is discarded."""
    try:
        error = _s().stop_exchange(ex, stop)
    except BaseException:
        _s().discard_exchange(ex, workdir)
        raise
    if error is not None:
        _s().discard_exchange(ex, workdir)
        return error
    return _s().finish_host(ex, workdir)


def origin_branch_ref(branch: str) -> str:
    """The host's remote-tracking ref of `branch` on `origin` (e.g. a result anchor, #581)."""
    return f"{_REMOTE_REFS}origin/{branch}"


def default_branch_refs(workdir: str) -> tuple[str, ...]:
    """The worktree's remote default branch as a ref (`origin/HEAD`, else `origin/main|master`) — the
    usual diff base of lint/test scripts (`--base origin/main`). Empty when there is none."""
    head = _s()._run_git(workdir, "symbolic-ref", "-q", f"{_REMOTE_REFS}origin/HEAD").stdout.decode().strip()
    candidates = (head, f"{_REMOTE_REFS}origin/main", f"{_REMOTE_REFS}origin/master")
    refs: list[str] = []
    for ref in filter(None, candidates):
        if _s()._run_git(workdir, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}").returncode == 0:
            refs.append(ref)
            break
    return tuple(refs)
