"""Agent env allowlist — agent processes only get the variables they need (ADR 0050).

Rationale: a prompt injection can read and exfiltrate the agent processes' own environment
variables. Before ADR 0050 every CLI agent process inherited the complete
`os.environ` — including `GITHUB_TOKEN` and provider API keys. Now agent processes get
only the allowlist plus the variables passed explicitly per step
(`extra_env`, e.g. the `gh` identity of a `github_identity:` step).

The shared `opencode serve` process is not started by fabrikant — for it,
`fabrikant agent-env` prints the scrubbed env as `KEY=VALUE` lines (usable as a
systemd `EnvironmentFile` or Docker `--env-file`).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping

# Names agent processes always get (deliberately without secrets/provider keys).
AGENT_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "HOSTNAME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
)

# The agent CLIs' own auth variables (their working identity, no inherited fabrikant secrets).
# Backends pass them through explicitly via `_env()` (`passthrough`) — never `GITHUB_TOKEN`
# (that is fabrikant's API token).
CLAUDE_API_KEY_VAR = "ANTHROPIC_API_KEY"
CLAUDE_OAUTH_TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"  # nosec B105 # a variable name, not a token
CLAUDE_AUTH_VARS: tuple[str, ...] = (CLAUDE_API_KEY_VAR, CLAUDE_OAUTH_TOKEN_VAR)
# Anthropic API keys start with this prefix (`sk-ant-api03-…`); `claude setup-token` OAuth tokens do not
# (`sk-ant-oat01-…`). The connection states its explicit auth mode; this prefix only checks the secret fits it.
CLAUDE_API_KEY_PREFIX = "sk-ant-api"
# Explicit authentication modes (ADR 0052 amendment 2026-12-24) → the one CLI auth variable the secret fills.
CLAUDE_AUTH_VARS_BY_MODE: dict[str, str] = {
    "api_key": CLAUDE_API_KEY_VAR,
    "subscription": CLAUDE_OAUTH_TOKEN_VAR,
}
# What else steers Claude Code's model access: every `ANTHROPIC_*` variable (base URL, auth token, model
# overrides, Bedrock/Vertex endpoints) and the cloud-provider switches `CLAUDE_CODE_USE_*` (Bedrock, Vertex,
# Foundry), plus the Bedrock API key. A step authenticating with its connection's own secret drops all of
# them from the server-wide part of its env, so the deployment's default route cannot win or leak in.
CLAUDE_ROUTING_PREFIXES: tuple[str, ...] = ("ANTHROPIC_", "CLAUDE_CODE_USE_")
CLAUDE_ROUTING_VARS: tuple[str, ...] = (
    CLAUDE_OAUTH_TOKEN_VAR,
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "AWS_BEARER_TOKEN_BEDROCK",
)
CODEX_AUTH_VARS: tuple[str, ...] = ("OPENAI_API_KEY",)
COPILOT_AUTH_VARS: tuple[str, ...] = ("COPILOT_GITHUB_TOKEN",)

# Env name for the operator addition (comma-separated names).
EXTRA_ALLOWLIST_VAR = "FABRIKANT_AGENT_ENV_EXTRA"
# Server-side credentials that must never reach an agent process or a sandbox, even when listed in the
# allowlist or the extra list. The memory gateway credential authenticates the gateway, never the sandbox.
NEVER_AGENT_ENV: frozenset[str] = frozenset({"FABRIKANT_MEMORY_GATEWAY_TOKEN"})


def extra_allowlist_names(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Additional allowlist names from `FABRIKANT_AGENT_ENV_EXTRA` (comma-separated, exact)."""
    raw = (os.environ if environ is None else environ).get(EXTRA_ALLOWLIST_VAR, "")
    return frozenset(n.strip() for n in raw.split(",") if n.strip())


def claude_auth_env(mode: str, secret: str) -> dict[str, str]:
    """A claude_code connection secret as the one CLI auth variable its explicit ``mode`` names:
    ``api_key`` → ``ANTHROPIC_API_KEY``, ``subscription`` → ``CLAUDE_CODE_OAUTH_TOKEN``.

    The secret is never sniffed for its shape here; callers validate the fit to the mode when saving/using it."""
    var = CLAUDE_AUTH_VARS_BY_MODE.get(mode)
    if var is None:
        raise ValueError(f"unknown Claude auth mode: {mode!r}")
    return {var: secret}


def is_claude_routing_var(name: str) -> bool:
    """Does ``name`` select Claude Code's model provider or credentials (see ``CLAUDE_ROUTING_PREFIXES``)?"""
    return name in CLAUDE_ROUTING_VARS or name.startswith(CLAUDE_ROUTING_PREFIXES)


def passthrough(names: tuple[str, ...]) -> dict[str, str]:
    """The set variables from `names` (from `os.environ`) — deliberate hand-over of the
    CLI's own auth, not inheritance (ADR 0050)."""
    return {n: os.environ[n] for n in names if os.environ.get(n)}


def build_agent_env(
    extra: Mapping[str, str] | None = None, drop: Callable[[str], bool] | None = None
) -> dict[str, str]:
    """Complete env for an agent process: allowlist (from `os.environ`) + `extra`.

    `extra` (adapter additions like `COPILOT_AUTO_UPDATE` or per-step `extra_env`, e.g. the
    `gh` identity) is laid over the allowlist and always wins. Only names from the
    allowlist are taken from `os.environ` — everything else (secrets,
    provider keys, `FABRIKANT_*` configuration) stays out. `drop` removes names from the
    server-wide part even when `FABRIKANT_AGENT_ENV_EXTRA` lists them (never from `extra`).
    """
    allowed = set(AGENT_ENV_ALLOWLIST) | extra_allowlist_names()
    env = {k: v for k, v in os.environ.items() if k in allowed and k not in NEVER_AGENT_ENV and not (drop and drop(k))}
    if extra:
        env.update(extra)
    return env
