"""Environment for git commands fabrikant runs on the host.

Worktrees hold content from the repository and from agent sessions. Git runs code that such content can
select: hooks (``.git/hooks``, or a ``core.hooksPath`` that points into the worktree, as husky sets it up) and
an fsmonitor command. :func:`hardened_git_env` turns both off for every host git command, so none of it runs
with fabrikant's rights. It sets them through git's environment configuration (``GIT_CONFIG_COUNT``), which has
command-line precedence and so overrides the repository's own config.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Iterable, Mapping

GIT_CONFIG_COUNT = "GIT_CONFIG_COUNT"
GIT_CONFIG_KEY = "GIT_CONFIG_KEY_{}"
GIT_CONFIG_VALUE = "GIT_CONFIG_VALUE_{}"

HOOKS_PATH = "core.hooksPath"
FSMONITOR = "core.fsmonitor"
# A hooks directory that cannot contain a hook: no repository hook runs.
NO_HOOKS = os.devnull
# Hooks and fsmonitor off (see the module docstring).
HARDENED_CONFIG: tuple[tuple[str, str], ...] = ((HOOKS_PATH, NO_HOOKS), (FSMONITOR, "false"))


def _config_count(env: Mapping[str, str]) -> int:
    """Number of ``GIT_CONFIG_*`` entries ``env`` carries; 0 if the count is missing or malformed.

    git itself refuses to run with a malformed count; the count written back by :func:`append_config` is valid."""
    raw = env.get(GIT_CONFIG_COUNT, "").strip()
    return int(raw) if raw.isdigit() else 0


def append_config(base: Mapping[str, str], entries: Iterable[tuple[str, str]]) -> dict[str, str]:
    """``base`` plus the git config ``entries`` (key, value) through ``GIT_CONFIG_*``.

    Entries ``base`` already carries are preserved: the new ones are appended. Later entries win over earlier
    ones for the same key."""
    env = dict(base)
    count = _config_count(env)
    for key, value in entries:
        env[GIT_CONFIG_KEY.format(count)] = key
        env[GIT_CONFIG_VALUE.format(count)] = value
        count += 1
    env[GIT_CONFIG_COUNT] = str(count)
    return env


def hardened_git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """``base`` (default: the process environment) with repository hooks and fsmonitor off.

    Use it for every git command fabrikant runs on the host. Appended last, so it also wins over ``base``'s own
    ``GIT_CONFIG_*`` entries for the same keys."""
    return append_config(os.environ if base is None else base, HARDENED_CONFIG)


def basic_auth_headers(user: str, token: str) -> dict[str, str]:
    """HTTP headers that authenticate a git command as ``user`` with ``token`` (HTTP Basic)."""
    credentials = base64.b64encode(f"{user}:{token}".encode()).decode()
    return {"Authorization": f"Basic {credentials}"}
