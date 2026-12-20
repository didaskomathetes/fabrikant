"""Static check of environment variables referenced by spec step commands.

The check is additive and conservative: a shell command that needs a variable passes it into the
run environment (the process environment in-process, or the run-Job env lists / secret references
in dispatcher mode). Shell references that require a value (``${VAR}``, ``${VAR:?message}``,
``${VAR?message}``) are collected from step ``cmd`` strings (including ``verify`` checks) and
``pr_review`` ``fix_checks``; fallback forms such as ``${VAR:-default}`` are ignored because the
shell supplies a value. A name the step defines itself (its ``env:`` mapping or an assignment in
the same command), or that fabrikant injects for the step (``FABRIKANT_RUN_ID``, the agent env
allowlist, a ``github_identity`` token), never counts as missing.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from . import agentenv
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
from .i18n import t

#: ``${NAME}``, ``${NAME:?message}`` and ``${NAME?message}`` — required references only.
_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?\?[^}]*)?\}")
#: A variable assignment in the command itself (``NAME=value`` or ``export NAME=value``).
_ASSIGN_RE = re.compile(r"(?:^|[;&|()\s])(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=")
_PROJECT_ENV_VARS = (ENV_FILE_VAR, PROJECT_ENV_FILE_VAR, COMMIT_VIA_VAR)


@dataclass(frozen=True, slots=True)
class EnvReference:
    """One environment variable a spec command references, and where it is referenced."""

    name: str
    where: str


class MissingEnvError(ValueError):
    """The spec references environment variables the run environment does not provide."""


def _walk_steps(steps: object, prefix: str) -> Iterator[tuple[str, dict]]:
    """``(location, step)`` for every step, including nested ``verify.checks``."""
    if not isinstance(steps, list):
        return
    for i, step in enumerate(steps):
        if isinstance(step, dict):
            where = f"{prefix} {i}"
            yield where, step
            yield from _walk_steps(step.get("checks"), f"{where}: verify-Check")


def _iter_steps(spec: Mapping[str, Any], loop_name: str | None) -> Iterator[tuple[str, dict]]:
    """Steps of one loop (or every loop) with their location."""
    loops = spec.get("loops")
    if not isinstance(loops, Mapping):
        return
    for lname, ldef in loops.items():
        if loop_name is not None and lname != loop_name:
            continue
        if isinstance(ldef, Mapping):
            yield from _walk_steps(ldef.get("steps"), f"loop {lname} step")


def _run_id_env() -> str:
    """Name of the run-id variable fabrikant adds to shell and one-shot agent steps."""
    from .steps.shell import RUN_ID_ENV

    return RUN_ID_ENV


def _step_provided(step: Mapping[str, Any]) -> set[str]:
    """Names the step itself provides to its command."""
    names = {_run_id_env()}
    env = step.get("env")
    if isinstance(env, Mapping):
        names.update(str(k) for k in env)
    if step.get("github_identity"):
        names.update((GH_CLI_TOKEN_VAR, GH_TOKEN_ENV["dev"], GH_IDENTITY_VAR))
    return names


def _command_references(command: str, where: str) -> list[EnvReference]:
    """Required env references in one shell command, minus variables the command assigns itself."""
    assigned = set(_ASSIGN_RE.findall(command))
    found: list[EnvReference] = []
    seen: set[str] = set()
    for match in _ENV_REF_RE.finditer(command):
        name = match.group(1)
        if name in assigned or name in seen:
            continue
        seen.add(name)
        found.append(EnvReference(name, where))
    return found


def referenced_env(spec: Mapping[str, Any], *, loop_name: str | None = None) -> list[EnvReference]:
    """All command references in ``spec`` (or only loop ``loop_name``), in step/command order."""
    refs: list[EnvReference] = []
    for where, step in _iter_steps(spec, loop_name):
        provided = _step_provided(step)
        commands: list[tuple[str, Any]] = [(where, step.get("cmd"))]
        fix_checks = step.get("fix_checks")
        if isinstance(fix_checks, list):
            commands.extend((f"{where}: fix_check {i}", cmd) for i, cmd in enumerate(fix_checks))
        for location, command in commands:
            if not isinstance(command, str):
                continue
            refs.extend(ref for ref in _command_references(command, location) if ref.name not in provided)
    return refs


def base_env_names() -> frozenset[str]:
    """Variables the run environment always provides: agent allowlist and the step run id."""
    return frozenset({_run_id_env(), *agentenv.AGENT_ENV_ALLOWLIST})


def spec_env_names(spec: Mapping[str, Any] | None) -> set[str]:
    """Variables fabrikant derives from the project spec for its subprocess environment."""
    if not spec:
        return set()
    names: set[str] = set()
    if spec.get(SPEC_ENV_FILE_KEY):
        names.update(_PROJECT_ENV_VARS)
    if spec.get(SPEC_COMMIT_VIA_KEY):
        names.add("FABRIKANT_COMMIT_VIA")
    return names


def run_env_names(environ: Mapping[str, str] | None = None, spec: Mapping[str, Any] | None = None) -> set[str]:
    """Names provided by the local/in-process run environment (process env plus built-ins)."""
    env = os.environ if environ is None else environ
    return set(env) | set(base_env_names()) | spec_env_names(spec)


def missing_env_references(
    spec: Mapping[str, Any],
    available: Iterable[str],
    *,
    loop_name: str | None = None,
) -> list[EnvReference]:
    """References of ``spec`` whose name is absent from ``available`` (plus derived spec vars)."""
    names = set(available) | set(base_env_names()) | spec_env_names(spec)
    return [ref for ref in referenced_env(spec, loop_name=loop_name) if ref.name not in names]


def missing_env_message(missing: Iterable[EnvReference], *, hint: bool = True) -> str:
    """Error/warning text naming every missing variable and where it is referenced."""
    items = list(missing)
    names = ", ".join(dict.fromkeys(ref.name for ref in items))
    details = "; ".join(f"{ref.name} ({ref.where})" for ref in items)
    key = "spec_env.missing_with_hint" if hint else "spec_env.missing"
    return t(key, names=names, details=details)


def configured_run_env_names(
    environ: Mapping[str, str] | None = None, spec: Mapping[str, Any] | None = None
) -> set[str]:
    """Names the run environment will provide in this process's configured mode.

    With the ``k8s-job`` launcher (dispatcher mode) the run Job pod only receives the configured
    run-Job env lists, secret references and built-ins, never the server's own environment.
    Otherwise runs execute in-process and see the process environment."""
    env = os.environ if environ is None else environ
    from . import config

    if config.configured_launcher() == "k8s-job":
        from .k8s.settings import K8sSettings, run_job_env_names

        try:
            settings = K8sSettings.from_env(env)
        except ValueError:
            return run_env_names(env, spec)
        return set(run_job_env_names(settings, env)) | set(base_env_names()) | spec_env_names(spec)
    return run_env_names(env, spec)
