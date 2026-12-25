"""Static check of environment variables referenced by spec step commands.

The check is additive and conservative: a shell command that needs a variable passes it into the
run environment (the process environment in-process, or the run-Job env lists / secret references
in dispatcher mode). Shell references that require a value (``${VAR}``, ``${VAR:?message}``,
``${VAR?message}``) are collected from step ``cmd`` strings (including ``verify`` checks) and
``pr_review`` ``fix_checks``; fallback forms such as ``${VAR:-default}`` are ignored because the
shell supplies a value. Literal references in single quotes and backslash-escaped ``$`` are ignored.
A name the step defines itself (its ``env:`` mapping or a preceding assignment in the same command),
or that fabrikant injects for the step (``FABRIKANT_RUN_ID``, the agent env, spec-dependent engine
variables, a ``github_identity`` token), never counts as missing.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from .envvars import RUN_ID_ENV
from .gitops import (
    COMMIT_VIA_VAR,
    ENV_FILE_VAR,
    GH_CLI_TOKEN_VAR,
    GH_IDENTITY_VAR,
    GH_TOKEN_ENV,
    PROJECT_ENV_FILE_VAR,
    SPEC_COMMIT_VIA_KEY,
    SPEC_ENV_FILE_KEY,
)
from .hosting.gitlab import GITLAB_BASE_URL_KEY, GITLAB_HOST_ENV, GITLAB_HOST_KEY
from .hosting.gitlab import TOKEN_ENV as GITLAB_TOKEN_ENV
from .hosting.select import GITLAB_BASE_URL_ENV, HOSTING_ENV, HOSTING_KEY, resolve_kind
from .i18n import t
from .pushpolicy import POLICY_ENV, PROTECTED_PATHS_KEY

#: ``${NAME}``, ``${NAME:?message}`` and ``${NAME?message}`` — required references only.
_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?\?[^}]*)?\}")
#: A variable assignment in the command itself (``NAME=value`` or ``export NAME=value``).
_ASSIGN_RE = re.compile(r"(?:^|[;&|()\s])(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=")
_PROJECT_ENV_VARS = (ENV_FILE_VAR, PROJECT_ENV_FILE_VAR, COMMIT_VIA_VAR)
_HOSTING_SPEC_VARS = {
    HOSTING_KEY: HOSTING_ENV,
    GITLAB_HOST_KEY: GITLAB_HOST_ENV,
    GITLAB_BASE_URL_KEY: GITLAB_BASE_URL_ENV,
}
_SEPARATORS = frozenset(";&|\n()")


@dataclass(frozen=True, slots=True)
class EnvReference:
    """One environment variable a spec command references, and where it is referenced."""

    name: str
    where: str


class MissingEnvError(ValueError):
    """The spec references environment variables the run environment does not provide."""


def _iter_steps(spec: Mapping[str, Any], loop_name: str | None) -> Iterator[tuple[str, dict]]:
    """Steps of one loop (or every loop) with their location, using the spec walker."""
    loops = spec.get("loops")
    if not isinstance(loops, Mapping):
        return
    from .specs import _walk_spec_steps

    prefix = f"loop {loop_name} " if loop_name is not None else ""
    for where, step in _walk_spec_steps(dict(spec)):
        if not prefix or where.startswith(prefix):
            yield where, step


def _run_id_env() -> str:
    """Name of the run-id variable fabrikant adds to shell and one-shot agent steps."""
    return RUN_ID_ENV


def _step_provided(step: Mapping[str, Any], host_kind: str = "github") -> set[str]:
    """Names the step itself provides to its command."""
    names = {_run_id_env()}
    env = step.get("env")
    if isinstance(env, Mapping):
        names.update(str(k) for k in env)
    if step.get("github_identity"):
        if host_kind == "gitlab":
            names.add(GITLAB_TOKEN_ENV)
        else:
            names.update((GH_CLI_TOKEN_VAR, GH_TOKEN_ENV["dev"], GH_IDENTITY_VAR))
    return names


def _next_quote(quote: str, ch: str) -> str:
    """The quote state after ``ch``: closes ``quote`` when it matches, else unchanged."""
    return "" if quote and ch == quote else quote


def _blank_escape(expandable: list[str], plain: list[str], i: int) -> None:
    """Blank the backslash at ``i`` and the character it escapes in both masks."""
    expandable[i] = plain[i] = " "
    if i + 1 < len(expandable):
        expandable[i + 1] = plain[i + 1] = " "


def _shell_masks(command: str) -> tuple[str, str]:
    """Same-length views of ``command``: expandable text (single quotes and escaped chars blanked) and
    unquoted text (double-quoted content blanked too), so regexes keep their original positions."""
    expandable = list(command)
    plain = list(command)
    quote = ""
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote == "'":
            expandable[i] = plain[i] = " "
            quote = _next_quote(quote, ch)
            i += 1
            continue
        if ch == "\\":
            _blank_escape(expandable, plain, i)
            i += 2
            continue
        if quote == '"':
            plain[i] = " "
            quote = _next_quote(quote, ch)
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            expandable[i] = plain[i] = " "
        i += 1
    return "".join(expandable), "".join(plain)


def _assigned_before(
    pos: int,
    name: str,
    assignments: list[tuple[int, int, str]],
    separators: list[int],
) -> bool:
    """Whether an earlier command segment assigned ``name`` before the reference at ``pos``."""
    return any(
        assigned == name and start < pos and any(end <= separator < pos for separator in separators)
        for start, end, assigned in assignments
    )


def _command_references(command: str, where: str) -> list[EnvReference]:
    """Required env references in one shell command, minus variables an earlier command segment assigns."""
    expandable, plain = _shell_masks(command)
    separators = [i for i, ch in enumerate(plain) if ch in _SEPARATORS]
    assignments = [(m.start(), m.end(), m.group(1)) for m in _ASSIGN_RE.finditer(plain)]
    found: list[EnvReference] = []
    seen: set[str] = set()
    for match in _ENV_REF_RE.finditer(expandable):
        name = match.group(1)
        if name in seen or _assigned_before(match.start(), name, assignments, separators):
            continue
        seen.add(name)
        found.append(EnvReference(name, where))
    return found


def referenced_env(spec: Mapping[str, Any], *, loop_name: str | None = None) -> list[EnvReference]:
    """All command references in ``spec`` (or only loop ``loop_name``), in step/command order."""
    refs: list[EnvReference] = []
    kind = resolve_kind(spec=dict(spec))
    for where, step in _iter_steps(spec, loop_name):
        provided = _step_provided(step, kind)
        commands: list[tuple[str, Any]] = [(where, step.get("cmd"))]
        fix_checks = step.get("fix_checks")
        if isinstance(fix_checks, list):
            commands.extend((f"{where}: fix_check {i}", cmd) for i, cmd in enumerate(fix_checks))
        for location, command in commands:
            if not isinstance(command, str):
                continue
            refs.extend(ref for ref in _command_references(command, location) if ref.name not in provided)
    return refs


def base_env_names(environ: Mapping[str, str] | Iterable[str] | None = None) -> frozenset[str]:
    """Variables the actual environment provides plus the step run id."""
    env = os.environ if environ is None else environ
    return frozenset({_run_id_env(), *env})


def spec_env_names(spec: Mapping[str, Any] | None) -> set[str]:
    """Variables fabrikant derives from the project spec for its subprocess environment."""
    if not spec:
        return set()
    names: set[str] = set()
    if spec.get(SPEC_ENV_FILE_KEY):
        names.update(_PROJECT_ENV_VARS)
    if spec.get(SPEC_COMMIT_VIA_KEY):
        names.add("FABRIKANT_COMMIT_VIA")
    if spec.get(PROTECTED_PATHS_KEY):
        names.add(POLICY_ENV)
    for key, var in _HOSTING_SPEC_VARS.items():
        if str(spec.get(key) or "").strip():
            names.add(var)
    return names


def run_env_names(environ: Mapping[str, str] | None = None, spec: Mapping[str, Any] | None = None) -> set[str]:
    """Names provided by the local/in-process run environment (process env plus built-ins)."""
    env = os.environ if environ is None else environ
    return set(base_env_names(env)) | spec_env_names(spec)


def missing_env_references(
    spec: Mapping[str, Any],
    available: Iterable[str],
    *,
    loop_name: str | None = None,
) -> list[EnvReference]:
    """References of ``spec`` whose name is absent from ``available`` (plus derived spec vars)."""
    names = set(base_env_names(available)) | spec_env_names(spec)
    return [ref for ref in referenced_env(spec, loop_name=loop_name) if ref.name not in names]


def missing_env_message(missing: Iterable[EnvReference], *, hint: bool = True) -> str:
    """Error/warning text naming every missing variable and where it is referenced."""
    items = list(missing)
    names = ", ".join(dict.fromkeys(ref.name for ref in items))
    details = "; ".join(f"{ref.name} ({ref.where})" for ref in items)
    if hint:
        return t("spec_env.missing_with_hint", names=names, details=details)
    return t("spec_env.missing", names=names, details=details)


def configured_run_env_names(
    environ: Mapping[str, str] | None = None, spec: Mapping[str, Any] | None = None
) -> set[str]:
    """Names the run environment will provide in this process's configured mode.

    With the ``k8s-job`` launcher (dispatcher mode) the run Job pod only receives the configured
    run-Job env lists, secret references and built-ins, never the server's own environment.
    Otherwise runs execute in-process and see the process environment."""
    env = os.environ if environ is None else environ
    from .launcher.registry import configured_job_env_names

    job_names = configured_job_env_names(env)
    if job_names is None:
        return run_env_names(env, spec)
    return set(base_env_names(job_names)) | spec_env_names(spec)
