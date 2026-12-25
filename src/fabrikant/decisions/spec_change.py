"""``spec_change`` decision requests (ADR 0078, decision 11 and "Stage 3: ``spec_change``").

A change to a project spec. The creator (the chat copilot, an MCP session, the API) sends a patch — loops to set
(merged per loop), ``remove_loops``, ``description``, ``max_parallel`` — or the complete new text, plus the
``base_hash`` it read. The kind renders the complete new spec from the file at that hash, validates exactly those
bytes, refuses secret values the change introduces, and stores the subject whole: the spec's identity and source,
the source revision, ``base_hash``, the base text, the complete new text and its hash (the expected result).

Where the spec lives decides who decides (decision 11):

- **``PROJECTS_DIR``:** the response in fabrikant is the decision. An approval writes the file — an ``external``
  effect with a compare-and-set on the file hash (base → write; already the result → done; anything else →
  ``stale``). The reconciler compares the file's hash with the expected result hash. Refused on Kubernetes, where
  the server's disk is not durable.
- **A target repository** (``.fabrikant/fabrikant.yaml``, ADR 0047): fabrikant commits the complete spec to the
  branch ``fabrikant/spec-change/<request id>`` on the code host and opens a pull request when the request is
  created. The merge is the decision: :func:`mirror_pull_requests` (the server's light reconcile) records a merge as
  ``applied`` and a close as ``rejected``; a response in fabrikant is refused. The branch — derived from the request
  id — is the idempotency key, the pull request the reconciler.
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import config
from ..context import untrusted_blocks
from ..failures import classify_exception
from ..gitops.env import hardened_git_env
from ..i18n import t
from ..runmodel import DecisionStatus, FailureKind
from ..secrets import MASKED_VALUE, REDACTED, is_secret_key, redact_for_agent, redact_text, secret_shapes
from ..spec_sources import TARGET_SPEC_DIR_NAMES
from ..spec_yaml import DuplicateKeyError, load_yaml
from ..specs import (
    SpecConflict,
    SpecUpdate,
    load_project,
    render_update,
    spec_hash,
    spec_write_lock,
    validate_spec_text,
    write_spec_text,
)
from . import store as _store
from .kinds import CreationDeferred, EffectClass, Kind, SubjectStale, register_kind
from .model import DecisionRequest, RequestInvalid
from .runlink import human_decision_block

log = logging.getLogger("fabrikant.decisions.spec_change")

KIND = "spec_change"
SOURCE_PROJECTS_DIR = "projects_dir"
SOURCE_TARGET_REPO = "target_repo"
#: The complete new spec is stored and shown whole: larger ones are refused (decision 3).
MAX_CONTENT_BYTES = 256 * 1024
REASON_MAX_CHARS = 2_000
#: Characters of a host error kept as a failed request's result.
RESULT_MAX_CHARS = 2_000
DIFF_CONTEXT_LINES = 3
GIT_TIMEOUT_S = 10
BRANCH_PREFIX = "fabrikant/spec-change/"
#: The only branches a target-repository request writes (``dr_`` and the hex of a request id).
BRANCH_RE = re.compile(re.escape(BRANCH_PREFIX) + r"dr_[0-9a-f]{8,64}")
#: Set in a Kubernetes pod: the server's disk does not survive it, so ``PROJECTS_DIR`` is not a durable source.
KUBERNETES_ENV = "KUBERNETES_SERVICE_HOST"
#: ``context`` keys only fabrikant sets: the pull request of a target-repository request.
CONTEXT_PR = "pull_request"
#: Subject fields an agent never reads (:meth:`SpecChange.agent_subject`).
AGENT_HIDDEN_SUBJECT = frozenset({"base", "content"})
#: Values that reference a secret instead of holding one (``${GITHUB_TOKEN}``, ``{{ vars.x }}``, ``env:NAME``).
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _is_reference(value: str) -> bool:
    """True when ``value`` names a secret instead of holding one."""
    text = value.strip()
    if text.startswith("${"):
        return len(text) >= 4 and text.endswith("}") and "}" not in text[2:-1]
    if text.startswith("env:"):
        return _ENV_NAME_RE.fullmatch(text[4:]) is not None
    if text.startswith("$"):
        return _ENV_NAME_RE.fullmatch(text[1:]) is not None
    return len(text) >= 4 and text.startswith("{{") and text.endswith("}}") and "\n" not in text


_KEY_LINE_RE = re.compile(
    r"^(?P<lead>\s*+(?:-\s++)?)(?P<key>[^\s:#'\"][^\s:#]*+(?:\s+[^\s:#]++)*+|'[^']*+'|\"[^\"]*+\")"
    r"(?P<sep>\s*+:\s++)(?P<value>\S[^\n]*)$"
)
_FINGERPRINT_SALT = os.urandom(16)  # per process: before/after of one review compare, nothing else does
FINGERPRINT_HEX_LEN = 6


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- the spec's source


@dataclass(frozen=True)
class SpecSource:
    """Where a project's spec lives and so who decides a change to it."""

    kind: str
    path: Path
    #: Shown and stored: relative to ``PROJECTS_DIR`` or to the repository root.
    relpath: str
    repo: str = ""
    root: Path | None = None
    spec: Mapping[str, Any] | None = None


def spec_source(project: str) -> SpecSource:
    """The source of ``project``'s spec; :class:`RequestInvalid` for a project or source that cannot change."""
    spec = load_project(project)
    if not spec or not spec.get("_path"):
        raise RequestInvalid(t("spec_change.unknown_project", project=project))
    path = Path(spec["_path"]).resolve()
    projects_dir = config.PROJECTS_DIR.resolve()
    if path.is_relative_to(projects_dir):
        if os.environ.get(KUBERNETES_ENV):
            raise RequestInvalid(t("spec_change.projects_dir_not_durable"))
        return SpecSource(SOURCE_PROJECTS_DIR, path, str(path.relative_to(projects_dir)), spec=spec)
    root = path.parent.parent
    if path.parent.name in TARGET_SPEC_DIR_NAMES and (root / ".git").exists():
        repo = str(spec.get("github") or "").strip()
        if not repo:
            raise RequestInvalid(t("spec_change.target_needs_repo", project=project))
        return SpecSource(SOURCE_TARGET_REPO, path, str(path.relative_to(root)), repo=repo, root=root, spec=spec)
    raise RequestInvalid(t("spec_change.source_unsupported", project=project, path=path))


def _source_revision(source: SpecSource) -> str:
    """The commit the target repository's checkout is at (``""`` for ``PROJECTS_DIR``: the hash identifies it)."""
    if source.root is None:
        return ""
    try:
        out = subprocess.run(
            ["git", "-C", str(source.root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            env=hardened_git_env(),
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip()


# --------------------------------------------------------------------------- building the subject


#: What agents read in place of a secret: a secret key's whole value, and a secret pattern inside a text.
MASKS = (MASKED_VALUE, REDACTED)


def _has_mask(node: Any) -> bool:
    """Whether a mask is anywhere in ``node`` (also inside a longer text: ``Bearer [REDACTED]``)."""
    if isinstance(node, dict):
        return any(_has_mask(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_mask(v) for v in node)
    return isinstance(node, str) and any(mask in node for mask in MASKS)


def _unmask(patch: Any, base: Any) -> Any:
    """``patch`` with every masked value the creator echoed back replaced by the base's value (agents read specs
    masked: ``***redacted***`` for a secret key's value, ``[REDACTED]`` for a secret pattern in a text). A value is
    restored only from the same item of the base — the same key, the list element with the same ``name``, or the
    one element that is equal once masked — and only where it is exactly what the creator read there. A mask
    anywhere else (a changed text around it, an element that moved, a base without that value) is refused: writing
    it would overwrite the secret with the mask."""
    if isinstance(patch, dict):
        base_map = base if isinstance(base, dict) else {}
        out = {}
        for key, value in patch.items():
            if value == MASKED_VALUE and is_secret_key(key):
                if base_map.get(key) is None:
                    raise RequestInvalid(t("spec_change.masked_without_base"))
                out[key] = base_map[key]
            else:
                out[key] = _unmask(value, base_map.get(key))
        return out
    if isinstance(patch, list):
        base_list = base if isinstance(base, list) else []
        return [_unmask_item(item, base_list) for item in patch]
    if not _has_mask(patch):
        return patch
    if base is None:
        raise RequestInvalid(t("spec_change.masked_without_base"))
    if redact_for_agent(base) == patch:
        return base
    raise RequestInvalid(t("spec_change.masked_moved"))


def _unmask_item(item: Any, base_list: list) -> Any:
    """One list element of a patch: unmasked against the same element of the base (see :func:`_unmask`)."""
    if not _has_mask(item):
        return item
    if isinstance(item, dict) and item.get("name") is not None:
        named = [b for b in base_list if isinstance(b, dict) and b.get("name") == item["name"]]
        if len(named) == 1:
            return _unmask(item, named[0])
    same = [b for b in base_list if redact_for_agent(b) == item]
    if same and all(b == same[0] for b in same):
        return same[0]
    raise RequestInvalid(t("spec_change.masked_moved"))


def masked_lines(base_text: str, new_text: str) -> list[str]:
    """The lines the change adds or changes that hold a mask (``***redacted***``, ``[REDACTED]``): written, the mask
    would replace the secret the base has there."""
    added = (
        ln[1:]
        for ln in difflib.unified_diff(base_text.splitlines(), new_text.splitlines(), lineterm="", n=0)
        if ln.startswith("+") and not ln.startswith("+++")
    )
    return [ln for ln in added if any(mask in ln for mask in MASKS)]


def _leaves(node: Any, path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], Any]]:
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _leaves(v, (*path, str(k)))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _leaves(v, (*path, str(i)))
    else:
        yield path, node


def introduced_secrets(base_text: str, new_text: str) -> list[str]:
    """What looks like a secret among the values the change adds or changes (decision 3): a secret-shaped string
    anywhere (a token, a key, a password in a URL — also in comments: the added lines count), and any literal under a
    secret-looking key. A reference (``${NAME}``) is not a secret; an unchanged, moved or removed one never counts."""
    found: list[str] = []
    added = [
        ln[1:]
        for ln in difflib.unified_diff(base_text.splitlines(), new_text.splitlines(), lineterm="", n=0)
        if ln.startswith("+") and not ln.startswith("+++")
    ]
    found += secret_shapes("\n".join(added))
    base = dict(_leaves(load_yaml(base_text) or {}))
    # A value the spec already holds is not introduced, wherever it moves (reordered steps keep their secrets).
    kept = {value for value in base.values() if isinstance(value, str)}
    for path, value in _leaves(load_yaml(new_text) or {}):
        if base.get(path) == value or value in kept or value in (None, "", MASKED_VALUE) or isinstance(value, bool):
            continue
        if any(is_secret_key(part) for part in path) and not (isinstance(value, str) and _is_reference(value)):
            found.append(t("spec_change.secret_under_key", key=".".join(path)))
    return list(dict.fromkeys(found))


def summarize(base_text: str, new_text: str) -> list[str]:
    """Value-free description of the change: loops added, changed, removed; top-level keys changed."""
    old, new = load_yaml(base_text) or {}, load_yaml(new_text) or {}
    out: list[str] = []
    old_loops, new_loops = old.get("loops") or {}, new.get("loops") or {}
    for name in sorted(old_loops.keys() | new_loops.keys()):
        if name not in old_loops:
            out.append(t("spec_change.loop_added", loop=name))
        elif name not in new_loops:
            out.append(t("spec_change.loop_removed", loop=name))
        elif old_loops[name] != new_loops[name]:
            out.append(t("spec_change.loop_changed", loop=name))
    for key in sorted((old.keys() | new.keys()) - {"loops"}):
        if old.get(key) != new.get(key):
            out.append(t("spec_change.field_changed", field=key))
    return out or [t("spec_change.text_only")]


def _render(project: str, subject: Mapping[str, Any], source: SpecSource) -> tuple[str, str, str]:
    """``(base_text, base_hash, new_text)`` of the creator's input; refuses what cannot be applied as asked."""
    base_hash = subject.get("base_hash")
    if not isinstance(base_hash, str) or not base_hash:
        raise RequestInvalid(t("spec_change.base_hash_required"))
    patch, content = subject.get("patch"), subject.get("content")
    if (patch is None) == (content is None):
        raise RequestInvalid(t("spec_change.patch_or_content"))
    try:
        if content is not None:
            if not isinstance(content, str):
                raise RequestInvalid(t("spec_change.patch_or_content"))
            base_raw = source.path.read_bytes()
            if hashlib.sha256(base_raw).hexdigest() != base_hash:
                raise SpecConflict(t("spec_change.stale_base"))
            base_text = base_raw.decode("utf-8")
            if MASKED_VALUE in content:
                raise RequestInvalid(t("spec_change.masked_in_content"))
            validate_spec_text(source.path, content)
            return base_text, base_hash, content
        if not isinstance(patch, Mapping):
            raise RequestInvalid(t("spec_change.patch_or_content"))
        base_doc = load_yaml(source.path.read_text(encoding="utf-8")) or {}
        unmasked = {key: _unmask(value, base_doc.get(key)) for key, value in patch.items()}
        rendered = render_update(project, SpecUpdate.from_payload(unmasked), base_hash=base_hash)
    except SpecConflict as e:
        raise RequestInvalid(t("spec_change.stale_base")) from e
    except (ValueError, OSError) as e:
        if isinstance(e, RequestInvalid):
            raise
        raise RequestInvalid(t("spec_change.invalid", error=e)) from e
    return rendered.base_text, rendered.base_hash, rendered.text


def build_subject(subject: Mapping[str, Any], *, project: str | None) -> dict[str, Any]:
    """The stored subject of a creator's ``{base_hash, patch | content, reason?}`` (complete or refused)."""
    if not project:
        raise RequestInvalid(t("spec_change.project_required"))
    source = spec_source(project)
    base_text, base_hash, new_text = _render(project, subject, source)
    if new_text == base_text:
        raise RequestInvalid(t("spec_change.no_change"))
    if masked_lines(base_text, new_text):
        raise RequestInvalid(t("spec_change.masked_in_content"))
    if len(new_text.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise RequestInvalid(t("spec_change.too_large", limit=MAX_CONTENT_BYTES))
    try:
        if (load_yaml(new_text) or {}).get("name", project) != project:
            raise RequestInvalid(t("spec_change.name_changed", project=project))
        if found := introduced_secrets(base_text, new_text):
            raise RequestInvalid(t("spec_change.secret", what=", ".join(found)))
        changes = summarize(base_text, new_text)
    except DuplicateKeyError as e:  # a duplicate key in base or content: refuse, naming key and both lines
        raise RequestInvalid(t("spec_change.invalid", error=e)) from e
    reason = subject.get("reason") or ""
    if not isinstance(reason, str) or len(reason) > REASON_MAX_CHARS:
        raise RequestInvalid(t("spec_change.reason_invalid", limit=REASON_MAX_CHARS))
    return {
        "spec": {"project": project, "source": source.kind, "path": source.relpath, "repo": source.repo},
        "source_revision": _source_revision(source),
        "base_hash": base_hash,
        "base": base_text,
        "content": new_text,
        "result_hash": _sha(new_text),
        "changes": changes,
        "reason": reason.strip(),
    }


# --------------------------------------------------------------------------- the review


def _mask_marker(value: str) -> str:
    """The mask with a short salted fingerprint: a removed or kept secret is recognisable on both sides of the diff
    without being shown (ADR 0066's masking)."""
    digest = hashlib.sha256(_FINGERPRINT_SALT + value.encode()).hexdigest()[:FINGERPRINT_HEX_LEN]
    return f"{MASKED_VALUE[:-3]}#{digest}***"


def mask_line(line: str) -> str:
    """One spec line for display: the value of a secret-looking key fingerprinted, secret patterns redacted. The
    change itself never adds a secret (it is refused), so only kept or removed values are masked."""
    m = _KEY_LINE_RE.match(line)
    if m and is_secret_key(m["key"].strip("'\"")):
        if _is_reference(m["value"]):
            return line  # a reference names a secret, it does not hold one
        return f"{m['lead']}{m['key']}{m['sep']}{_mask_marker(m['value'])}"
    return redact_text(line)


def mask_text(text: str) -> str:
    return "\n".join(mask_line(ln) for ln in text.splitlines())


_RAW_TAG = "\x00"


def _diff_view(text: str) -> list[str]:
    """The masked lines of ``text``; a line masking changed carries a fingerprint of its raw text behind
    :data:`_RAW_TAG`, so two lines that differ only in a secret do not compare equal."""
    out = []
    for raw in text.splitlines():
        shown = mask_line(raw)
        out.append(shown if shown == raw else f"{shown}{_RAW_TAG}{_mask_marker(raw)}")
    return out


def diff_lines(base_text: str, new_text: str) -> list[str]:
    """The unified diff of the file (masked), without the ``---``/``+++`` headers. A line whose raw text changed
    while its masked text stayed the same (a secret value changed) is marked, so the diff never hides it."""
    lines = [
        ln
        for ln in difflib.unified_diff(_diff_view(base_text), _diff_view(new_text), lineterm="", n=DIFF_CONTEXT_LINES)
        if not ln.startswith(("---", "+++"))
    ]
    removed = {ln[1:].split(_RAW_TAG)[0] for ln in lines if ln.startswith("-") and _RAW_TAG in ln}
    out = []
    for ln in lines:
        shown = ln.split(_RAW_TAG)[0]
        if ln.startswith("+") and _RAW_TAG in ln and shown[1:] in removed:
            shown += t("spec_change.secret_value_changed")
        out.append(shown)
    return out


# --------------------------------------------------------------------------- the kind


def _is_target(req: DecisionRequest) -> bool:
    return (req.subject.get("spec") or {}).get("source") == SOURCE_TARGET_REPO


def _projects_dir_path(req: DecisionRequest) -> Path:
    """The file a ``PROJECTS_DIR`` request writes — from the subject, inside ``PROJECTS_DIR`` or refused."""
    root = config.PROJECTS_DIR.resolve()
    path = (root / str((req.subject.get("spec") or {}).get("path", ""))).resolve()
    if not path.is_relative_to(root) or path == root:
        raise SubjectStale(t("spec_change.path_outside"))
    return path


class SpecChange(Kind):
    """A spec change: written by the response (``PROJECTS_DIR``) or merged on the code host (target repository)."""

    name = KIND
    blocks = False
    effect = EffectClass.EXTERNAL
    server_context = frozenset({CONTEXT_PR})
    reconcile_stale = True  # a PROJECTS_DIR spec whose file changed is stale (a local read; a target repo: never)

    def validate(self, subject: Mapping[str, Any], *, project: str | None, run_id: str | None = None) -> dict[str, Any]:
        return build_subject(subject, project=project)

    def summary(self, req: DecisionRequest) -> str:
        spec = req.subject.get("spec") or {}
        where = t("spec_change.via_pr") if _is_target(req) else ""
        return f"{spec.get('project', req.project)}: {', '.join(req.subject.get('changes') or [])}{where}"

    def review(self, req: DecisionRequest) -> dict[str, Any]:
        base, content = str(req.subject.get("base", "")), str(req.subject.get("content", ""))
        pr = req.context.get(CONTEXT_PR) or {}
        return {
            "spec": dict(req.subject.get("spec") or {}),
            "source_revision": req.subject.get("source_revision", ""),
            "base_hash": req.subject.get("base_hash", ""),
            "result_hash": req.subject.get("result_hash", ""),
            "changes": list(req.subject.get("changes") or []),
            "reason": req.subject.get("reason", ""),
            "diff": diff_lines(base, content),
            "content": mask_text(content),
            "decided_on_host": _is_target(req),
            "pull_request": dict(pr),
        }

    def agent_subject(self, req: DecisionRequest) -> dict[str, Any]:
        """Without ``base`` and ``content``: the spec texts hold secrets under keys that masking for agents does not
        see inside a text (``DB_PASSWORD: …``), and both together are three times a spec. The review has the diff
        and the new spec masked line by line."""
        return {k: v for k, v in req.subject.items() if k not in AGENT_HIDDEN_SUBJECT}

    def response_refused(self, req: DecisionRequest) -> str:
        if not _is_target(req):
            return ""
        url = (req.context.get(CONTEXT_PR) or {}).get("url", "")
        return t("spec_change.decided_on_host", url=url or "-")

    def stale_reason(self, req: DecisionRequest) -> str:
        if _is_target(req):
            return ""  # the code host shows its own conflicts; the merge decides
        try:
            current = spec_hash(_projects_dir_path(req))
        except (OSError, SubjectStale):
            return t("spec_change.file_missing")
        if current == req.subject.get("result_hash"):
            return ""
        return "" if current == req.subject.get("base_hash") else t("spec_change.stale_base")

    def apply(self, req: DecisionRequest) -> str:
        """Write the complete new spec: compare-and-set on the file hash under the spec's write lock."""
        if _is_target(req):
            raise SubjectStale(t("spec_change.decided_on_host", url="-"))
        path = _projects_dir_path(req)
        with spec_write_lock(path):
            try:
                current = spec_hash(path)
            except OSError as e:
                raise SubjectStale(t("spec_change.file_missing")) from e
            if current == req.subject["result_hash"]:
                return self._result(req, path)
            if current != req.subject["base_hash"]:
                raise SubjectStale(t("spec_change.stale_base"))
            write_spec_text(path, str(req.subject["content"]), backup=True)
        return self._result(req, path)

    def find_applied(self, req: DecisionRequest) -> str | None:
        """Reconciler: the file's hash is the expected result hash (``PROJECTS_DIR``), or the pull request is merged
        (target repository). Raises if the host cannot be asked."""
        if _is_target(req):
            merged = _pull_state(req)
            return merged.result if merged and merged.merged else None
        try:
            current = spec_hash(_projects_dir_path(req))
        except (OSError, SubjectStale):
            return None
        return self._result(req, _projects_dir_path(req)) if current == req.subject["result_hash"] else None

    def on_created(self, req: DecisionRequest) -> dict[str, Any] | None:
        """A target-repository request opens its pull request (the decision happens there). A passing host failure
        leaves the request pending: :func:`mirror_pull_requests` opens the pull request later."""
        if not _is_target(req):
            return None
        try:
            return {CONTEXT_PR: ensure_pull_request(req)}
        except Exception as e:
            if _transient(e):
                raise CreationDeferred(str(e)) from e
            raise

    def on_withdrawn(self, req: DecisionRequest) -> dict[str, Any] | None:
        """A withdrawn target-repository request closes its pull request, with a comment saying why."""
        return close_pull_request(req) if _is_target(req) else None

    def prompt_block(self, req: DecisionRequest, nonce: str) -> str:
        """The decision for the chat copilot's next suggestion (``Kind.prompt_block`` of stage 2)."""
        return decision_block(req, nonce)

    @staticmethod
    def _result(req: DecisionRequest, path: Path) -> str:
        return t("spec_change.written", path=path.name, hash=str(req.subject["result_hash"])[:12])


# --------------------------------------------------------------------------- target repositories


def _host(req: DecisionRequest) -> Any:
    from ..hosting import get_provider  # local: the code-host adapters only for target repositories

    spec = load_project(str(req.project)) or {}
    return get_provider(str(req.subject["spec"]["repo"]), spec)


def branch_name(req: DecisionRequest) -> str:
    """The idempotency key of a target-repository request: its branch on the code host, ``fabrikant/spec-change/``
    and the server-made request id — refused if it is anything else (this writes a ref outside the push service)."""
    branch = BRANCH_PREFIX + req.id
    if not BRANCH_RE.fullmatch(branch):
        raise RequestInvalid(t("spec_change.bad_branch", branch=branch))
    return branch


def ensure_pull_request(req: DecisionRequest) -> dict[str, Any]:
    """The request's pull request: the existing one (found by its branch), or a new branch with the complete spec
    and a pull request against the default branch. Safe to repeat."""
    host = _host(req)
    repo = str(req.subject["spec"]["repo"])
    branch = branch_name(req)
    found = [p for p in host.list_prs(repo, state="all", head=f"{repo.split('/')[0]}:{branch}") if p.head_ref == branch]
    if found:
        return _pr_ref(found[0])
    base = host.default_branch(repo)
    message = t("spec_change.commit_message", project=req.project, id=req.id)
    path = str(req.subject["spec"]["path"])
    # The branch starts at the commit the spec was read from, not at the default branch's head: a change made upstream
    # since is not reverted by this pull request; the host merges three ways and shows a conflict.
    revision = str(req.subject.get("source_revision") or "") or None
    files = [{"path": path, "content": req.subject["content"]}]
    host.commit_files(repo, branch, message, files, start_branch=base, start_sha=revision)
    body = t(
        "spec_change.pr_body",
        id=req.id,
        changes="\n".join(f"- {c}" for c in req.subject.get("changes") or []),
        reason=req.subject.get("reason") or "-",
        by=req.requested_by,
    )
    try:
        pr = host.create_pr(
            repo, title=t("spec_change.pr_title", project=req.project), head=branch, base=base, body=body
        )
    except Exception:
        # No pull request: the branch would be left behind (a retry starts it afresh).
        try:
            host.delete_branch(repo, branch)
        except Exception as cleanup:  # noqa: BLE001 — the original error is the one to report
            log.warning("spec change %s: branch %s left behind: %s", req.id, branch, redact_text(str(cleanup)))
        raise
    return _pr_ref(pr)


def close_pull_request(req: DecisionRequest) -> dict[str, Any] | None:
    """Close the request's open pull request with a comment (it was withdrawn); the context marks it closed.
    ``None`` when there is nothing to close."""
    ref = dict(req.context.get(CONTEXT_PR) or {})
    if not ref.get("number") or ref.get("closed"):
        return None
    host = _host(req)
    repo, number = str(req.subject["spec"]["repo"]), int(ref["number"])
    if host.get_pr(repo, number).state == "open":
        host.create_pr_comment(repo, number, t("spec_change.pr_withdrawn", id=req.id, by=req.decided_by or "-"))
        host.edit_pr(repo, number, state="closed")
    return {CONTEXT_PR: {**ref, "closed": True}}


def _transient(error: BaseException) -> bool:
    """Whether a host error is worth retrying later (:class:`~fabrikant.runmodel.FailureKind` ``transient``)."""
    return classify_exception(error).kind is FailureKind.TRANSIENT


def _pr_ref(pr: Any) -> dict[str, Any]:
    return {"number": pr.number, "url": pr.url, "branch": pr.head_ref}


@dataclass(frozen=True)
class PullState:
    """What the host says about a request's pull request."""

    merged: bool
    closed: bool
    by: str
    url: str
    result: str


def _pull_state(req: DecisionRequest) -> PullState | None:
    ref = req.context.get(CONTEXT_PR) or {}
    if not ref.get("number"):
        return None
    pr = _host(req).get_pr(str(req.subject["spec"]["repo"]), int(ref["number"]))
    raw = pr.raw or {}
    merged = pr.state == "merged" or bool(raw.get("merged") or raw.get("merged_at"))
    by = ((raw.get("merged_by") or raw.get("closed_by") or {}) or {}).get("login") or ""
    sha = raw.get("merge_commit_sha") or raw.get("merge_commit") or ""
    result = t("spec_change.merged", url=pr.url, sha=str(sha)[:12] or "-")
    return PullState(merged, pr.state in ("closed", "merged"), by, pr.url, result)


#: Backoff of a request whose mirror failed: first wait, doubled per failure, capped.
MIRROR_BACKOFF_FIRST_S = 30.0
MIRROR_BACKOFF_MAX_S = 3600.0


@dataclass
class _Backoff:
    failures: int
    retry_at: float


_mirror_backoff: dict[str, _Backoff] = {}
_mirror_guard = threading.Lock()


def _due(request_id: str, now: float) -> bool:
    with _mirror_guard:
        backoff = _mirror_backoff.get(request_id)
    return backoff is None or now >= backoff.retry_at


def _failed(request_id: str, now: float, error: BaseException) -> None:
    with _mirror_guard:
        failures = _mirror_backoff[request_id].failures + 1 if request_id in _mirror_backoff else 1
        wait = min(MIRROR_BACKOFF_FIRST_S * 2 ** (failures - 1), MIRROR_BACKOFF_MAX_S)
        _mirror_backoff[request_id] = _Backoff(failures, now + wait)
    log.warning(
        "spec change %s: the code host failed (%d in a row, next try in %.0f s): %s",
        request_id,
        failures,
        wait,
        redact_text(str(error)),
    )


def _succeeded(request_id: str) -> None:
    with _mirror_guard:
        _mirror_backoff.pop(request_id, None)


def mirror_pull_requests(
    projects: Mapping[str, Any] | None = None, clock: Any = time.monotonic
) -> list[DecisionRequest]:
    """Mirror the code host's decision on pending target-repository requests (the server's light reconcile): a merge
    → ``applied`` (decided by the host login, the note links the pull request), a close → ``rejected``. A request
    whose pull request was never opened (a crash or a passing host failure after the request was stored) gets it now;
    one the host refuses for good ends ``failed``. A withdrawn request's pull request that is still open is closed.
    Returns the requests that changed; one request's error is logged and backs it off (doubling, at most an hour)
    without stopping the others."""
    ds = _store.decision_store()
    changed: list[DecisionRequest] = []
    for status, mirror in ((DecisionStatus.PENDING, _mirror_one), (DecisionStatus.WITHDRAWN, _close_withdrawn)):
        cursor = None
        while True:
            page = ds.list(_store.Query(statuses=[status], kind=KIND, limit=_store.MAX_PAGE, cursor=cursor))
            for req in page.items:
                if not _is_target(req) or (projects is not None and req.project not in projects):
                    continue
                now = clock()
                if not _due(req.id, now):
                    continue
                try:
                    updated = mirror(ds, req)
                except Exception as e:  # noqa: BLE001 — logged, backed off, asked again later
                    _failed(req.id, now, e)
                    continue
                _succeeded(req.id)
                if updated:
                    changed.append(updated)
            if not (cursor := page.next_cursor):
                break
    return changed


def _close_withdrawn(ds: _store.DecisionStore, req: DecisionRequest) -> DecisionRequest | None:
    added = close_pull_request(req)
    if added:
        ds.add_context(req.id, added)
    return None  # a withdrawn request does not change: only its pull request does


def _mirror_one(ds: _store.DecisionStore, req: DecisionRequest) -> DecisionRequest | None:
    if not (req.context.get(CONTEXT_PR) or {}).get("number"):
        try:
            return ds.add_context(req.id, {CONTEXT_PR: ensure_pull_request(req)})
        except Exception as e:
            if _transient(e):
                raise
            return ds.transition(
                req.id,
                DecisionStatus.FAILED,
                expect=[DecisionStatus.PENDING],
                result=redact_text(str(e))[:RESULT_MAX_CHARS],
                decided_at=_store.utc_now(),
            )
    state = _pull_state(req)
    if state is None or not state.closed:
        return None
    decided = {
        "decided_by": f"host:{state.by}" if state.by else t("spec_change.host"),
        "decided_at": _store.utc_now(),
        "note": t("spec_change.host_note", url=state.url),
    }
    if state.merged:
        return ds.transition(
            req.id,
            DecisionStatus.APPLIED,
            expect=[DecisionStatus.PENDING],
            result=state.result,
            applied_at=_store.utc_now(),
            response="approve",
            **decided,
        )
    return ds.transition(req.id, DecisionStatus.REJECTED, expect=[DecisionStatus.PENDING], response="reject", **decided)


# --------------------------------------------------------------------------- decisions for later suggestions


RECENT_DECISIONS = 3
_DECIDED = (DecisionStatus.APPLIED, DecisionStatus.REJECTED)

# Fixed English prompt texts for the decision block (model prompts never depend on FABRIKANT_LANG).
_PROMPT_OUTCOME = "Outcome: {outcome} ({changes})"
_PROMPT_NOTE = "Note: {note}"
_PROMPT_BY = "Decided by {by} at {at}"


def recent_decisions(project: str, limit: int = RECENT_DECISIONS) -> list[DecisionRequest]:
    """The latest decided (applied or rejected) ``spec_change`` requests of ``project``, newest first."""
    query = _store.Query(statuses=_DECIDED, kind=KIND, project=project, newest_first=True, limit=limit)
    return _store.decision_store().list(query).items


def decision_block(req: DecisionRequest, nonce: str) -> str:
    """A human's decision on an earlier spec change as a trusted prompt block (the ``<human_decision>`` channel of
    stage 2, :func:`~fabrikant.decisions.runlink.human_decision_block`): the request id, the outcome, the note — only
    what the human decided and wrote. The change's reason was written by an agent and follows as untrusted context."""
    lines = [_PROMPT_OUTCOME.format(outcome=str(req.status), changes=", ".join(req.subject.get("changes") or []))]
    if req.note:
        lines.append(_PROMPT_NOTE.format(note=req.note))
    lines.append(_PROMPT_BY.format(by=req.decided_by or "-", at=req.decided_at or "-"))
    block = human_decision_block(req.id, nonce, "\n".join(lines))
    reason = req.subject.get("reason") or ""
    return block + (untrusted_blocks([(f"{req.id} reason", reason)]) if reason else "")


register_kind(SpecChange())
