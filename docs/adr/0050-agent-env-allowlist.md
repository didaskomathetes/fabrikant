# ADR 0050: Agent env allowlist — agent processes do not inherit `os.environ`

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-12-02: implemented in `src/fabrikant/agentenv.py`, used by the one-shot CLI backends; proposed); references fixed 2026-12-02
**Affects:** security (prompt injection exfiltration, OWASP ASI01/ASI03), one-shot CLI backends, `opencode serve` deployment.

## Context

Every agent process (claude-code, codex, copilot) so far inherited the complete `os.environ`
of the fabrikant process — among it `GITHUB_TOKEN` (API bearer, 60-min installation token),
`GITHUB_REVIEWER_TOKEN` and LLM provider keys (`FABRIKANT_LLM_*_API_KEY`). An agent is by
definition a process that works on untrusted input (issues, PR comments, web content):
a successful prompt injection can ask it to run `printenv`/`env` and exfiltrate the result,
e.g. via HTTP POST. The existing secret redaction (ADR 0026) only protects
logs, not the process environment.

## Decision

- **Allowlist base:** new module `fabrikant/agentenv.py`. `OneShotCliBackend.send_prompt`
  now builds the subprocess env via `build_agent_env()`: only the names from
  `AGENT_ENV_ALLOWLIST` (PATH, HOME, USER, TZ, XDG_*, … — 18 names, no secrets; deliberately without `PAGER`/`EDITOR`/`GIT_PAGER` as command knobs and without `PWD`/`SHLVL`) are
  taken over from `os.environ`.
- **Explicit hand-overs remain allowed:** `extra_env` (e.g. the `gh` identity of a
  `github_identity:` step via `gitops.github_env`) and adapter additions (`_env()`, e.g.
  `COPILOT_AUTO_UPDATE`) are laid over the allowlist and win. This is the
  intended boundary: what a step passes *deliberately*, the agent may see; what is only
  *inherited*, it may not.
- **Adapter hook changed:** `_env()` now returns additions, no longer an
  `os.environ` clone. Every CLI gets its **own auth** passed through explicitly
  (`agentenv.passthrough`): claude-code `ANTHROPIC_API_KEY`/`CLAUDE_CODE_OAUTH_TOKEN`,
  codex `OPENAI_API_KEY`, copilot `COPILOT_GITHUB_TOKEN` (fine-grained PAT, "Copilot
  Requests"). This is the CLI's working identity, not a fabrikant secret — without it the
  CLIs with env-based auth would no longer run. `GITHUB_TOKEN`/
  `GH_TOKEN` (fabrikant's API token) are **never** passed through; a step gets them only via `github_identity:`.
- **Steps without `github_identity:`** (one-shot CLI backends) get the allowlist, the CLI's own
  auth and the project settings (`subprocess_env()`: token file, `commit_via`). A
  GitHub token only if the project has a token file (`github_env_file`) — then the
  builder token via `token_overrides()`; otherwise none (previously inherited). This does not concern `opencode`
  steps: `opencode serve` is a process of its own (see below).
- **Operator addition:** `FABRIKANT_AGENT_ENV_EXTRA` (comma-separated names) extends the
  allowlist for deployments that want to give the agent further (non-sensitive) variables
  on purpose.
- **Shared `opencode serve` process:** it is not started by fabrikant, so it does
  not get the allowlist automatically. New: `fabrikant agent-env` prints the scrubbed env
  as `KEY=VALUE` lines — usable as a systemd `EnvironmentFile` or Docker `--env-file`.
  The list of deployment changes is in the README (agent backends).
- **`fabrikant agent-env`** skips variables whose value contains a line break
  (it would smuggle lines into the `EnvironmentFile`/`--env-file`).
- **Not affected:** shell steps (`process_env`/`token_overrides` in `gitops.py`) —
  their env is operator configuration (spec `env:`), not an exposure path for untrusted input;
  `gitops` processes need their tokens for the GitHub API.

## Consequences

- An injection can no longer pull credentials from the agent process's own environment
  (bypass paths: see residual risk) — `env` shows only ~23 harmless variables. Per-step GitHub identities remain
  (the agent needs them for `gh`). Their scope is a matter of token issuance: they should be
  least-privilege (developer or reviewer role, no admin PATs) — fabrikant does
  **not** enforce that here.
- Backends that silently accessed env keys (e.g. provider base URLs from
  the environment) now have to obtain them via `FABRIKANT_AGENT_ENV_EXTRA` or step configuration
  — deliberate configuration instead of implicit inheritance. Most frequent case:
  corporate proxy — `FABRIKANT_AGENT_ENV_EXTRA=HTTPS_PROXY,HTTP_PROXY,NO_PROXY` (proxy URLs
  can carry `user:pass@`, hence deliberately not a default).
- The shared `opencode serve` process remains vulnerable without a deployment change;
  `fabrikant agent-env` puts secure operation one command away.

## Residual risk

- **Files instead of env:** `HOME` stays on the allowlist. An agent as a host subprocess can still
  read the operator's files (`~/.config/gh`, `~/.ssh`, `~/.config/fabrikant/fabrikant.env`,
  `FABRIKANT_ENV_FILE`, …) and thus gets to the same tokens that were removed from the env.
- **`/proc/<ppid>/environ`:** an agent as a host subprocess can read the env of the fabrikant parent process
  (incl. `GITHUB_TOKEN`); the allowlist scrubs only the child's env, not the parent's.
  Reproduced empirically in the review of the implementation PR.
- This ADR does **not** close either path; the boundary is only provided by the per-run sandbox
  (ADR 0054: no host `/proc` mount, no host `HOME`). Until then the allowlist is
  hardening against the naive `printenv` path, not isolation.
- **Reach:** applies to the one-shot CLI backends. The default backend `opencode`
  (shared server) is only covered via `fabrikant agent-env` + a deployment change.
