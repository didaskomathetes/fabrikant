"""Central configuration: paths, constants, env loading, time, log lock.

Single source of truth for the runnable paths (RUNS_DIR, PROJECTS_DIR, …).
All modules reference `config.RUNS_DIR` / `config.PROJECTS_DIR` via
attribute access (not `from .config import RUNS_DIR`), so tests can swap the paths
via `monkeypatch.setattr(fabrikant.config, "RUNS_DIR", …)`.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from .i18n import t

_logger = logging.getLogger(__name__)

# The canonical GitHub host (provider selection, git authentication).
GITHUB_HOST = "github.com"
# GitHub's address for SSH through the HTTPS port.
GITHUB_SSH_HOST = "ssh.github.com"

# Read-only assets (web UI, loop templates, relay prompts, example specs) ship inside the package (ADR 0069).
PACKAGE_DIR = Path(__file__).resolve().parent
# Helper scripts packaged in the wheel (`src/fabrikant/scripts/` plus the repository's `scripts/` copied in
# at build time, ADR 0107), run on the host or in the agent container (`{fabrikant_scripts}`).
SCRIPTS_DIR = PACKAGE_DIR / "scripts"
_CHECKOUT_ROOT = PACKAGE_DIR.parent.parent
APP_DIR_NAME = "fabrikant"
ENV_FILE_NAME = "fabrikant.env"


def shipped_scripts_dirs() -> tuple[Path, ...]:
    """Directories whose helper scripts ship with this fabrikant version, in priority order.

    Installed wheel: only the package's ``scripts/``. In a source checkout the package directory holds
    ``pr-status.py`` (the full copy) while the repository's ``scripts/`` holds the rest (packed into the
    wheel at build time); the package copy wins on a name clash. Monkeypatching ``SCRIPTS_DIR`` replaces
    the list, so tests can exercise custom packaged copies without the checkout leaking in."""
    dirs = [SCRIPTS_DIR]
    if SCRIPTS_DIR == PACKAGE_DIR / "scripts" and is_source_checkout(_CHECKOUT_ROOT):
        dirs.append(_CHECKOUT_ROOT / "scripts")
    return tuple(dirs)


def shipped_scripts_dir() -> Path:
    """Single directory that contains all helper scripts shipped with this fabrikant version.

    Installed wheel: the package's ``scripts/``. Source checkout: the repository's ``scripts/`` (all
    helpers plus the ``pr-status.py`` shim that runs the packaged canonical copy). Monkeypatching
    ``SCRIPTS_DIR`` keeps that directory, so tests can substitute custom packaged copies."""
    dirs = list(shipped_scripts_dirs())
    if len(dirs) > 1:
        return dirs[-1]
    return dirs[0]


def user_home() -> Path:
    """The user's home directory, or a clear error if there is none.

    The default paths (env file, data, worktrees) are derived from it when the module is imported, so a
    missing home (no `HOME`, no passwd entry — e.g. a container with an arbitrary UID) cannot be deferred:
    set `HOME`, or set `FABRIKANT_HOME`, `FABRIKANT_ENV_FILE` and `XDG_STATE_HOME` explicitly."""
    try:
        return Path.home()
    except (RuntimeError, KeyError) as exc:  # no HOME and no passwd entry
        raise RuntimeError(
            "fabrikant: cannot determine the home directory (HOME is unset and the user has no passwd entry); "
            "set HOME, or FABRIKANT_HOME, FABRIKANT_ENV_FILE and XDG_STATE_HOME"
        ) from exc


# Default location of the operator's env file (tokens); overridable via FABRIKANT_ENV_FILE.
DEFAULT_ENV_FILE = str(user_home() / ".config" / "fabrikant" / ENV_FILE_NAME)


def is_source_checkout(root: Path) -> bool:
    """True if `root` is a fabrikant git/source checkout (`pyproject.toml` next to `src/fabrikant`)."""
    return (root / "pyproject.toml").is_file() and (root / "src" / APP_DIR_NAME).is_dir()


def default_home(env: Mapping[str, str], checkout_root: Path = _CHECKOUT_ROOT, cwd: Path | None = None) -> Path:
    """Writable installation home (run logs, state incl. the default SQLite run store, `fabrikant.env`), ADR 0069.

    `FABRIKANT_HOME` wins; then a directory scaffolded by `fabrikant init` (the cwd holds a `fabrikant.env`);
    a source checkout uses its own root (legacy/dev mode); an installed wheel falls back to
    `$XDG_DATA_HOME/fabrikant` (default `~/.local/share/fabrikant`)."""
    explicit = env.get("FABRIKANT_HOME", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    here = cwd or Path.cwd()
    if (here / ENV_FILE_NAME).is_file():
        return here
    if is_source_checkout(checkout_root):
        return checkout_root
    data_home = env.get("XDG_DATA_HOME", "").strip()
    base = Path(data_home).expanduser() if data_home else user_home() / ".local" / "share"
    return base / APP_DIR_NAME


FABRIKANT_HOME = default_home(os.environ)


# Set (to anything) to import fabrikant without the operator's `fabrikant.env`: the test suite does, so that
# local tokens and switches (e.g. FABRIKANT_SANDBOX) cannot change test results.
NO_ENV_FILE_VAR = "FABRIKANT_NO_ENV_FILE"


# Rotating credential keys that must NOT be copied into os.environ at import time. They are
# read fresh from the token file on every use (gitops._gh_token_safe); a value cached here at
# startup would go stale (a 1h installation token) and shadow the refreshed file (Issue #312).
# Defined here (not imported from gitops) to avoid a circular import: gitops imports config.
_ROTATING_TOKEN_KEYS = frozenset(
    {
        "GITHUB_TOKEN",
        "GITHUB_REVIEWER_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN_EXPIRES_AT",
        "GITHUB_REVIEWER_TOKEN_EXPIRES_AT",
        "GH_TOKEN_EXPIRES_AT",
    }
)


def _load_env_file(p: Path):
    """fabrikant.env: KEY=VALUE lines (os.environ wins).

    Explicitly UTF-8: loading runs on every `import fabrikant` — under
    `LC_ALL=C` (container, systemd) the default encoding would be ASCII and
    non-ASCII bytes in the file would crash the import.

    Rotating token keys (:data:`_ROTATING_TOKEN_KEYS`) are skipped: they are resolved from the
    token file on every use, so caching them here at startup would freeze a 1h installation
    token and shadow the file that an external refresh keeps updating (Issue #312).
    """
    if os.environ.get(NO_ENV_FILE_VAR) or not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k in _ROTATING_TOKEN_KEYS:
            continue
        os.environ.setdefault(k, v.strip().strip('"').strip("'"))


# Load before all env-dependent constants: e.g. FABRIKANT_DATA also takes effect from fabrikant.env.
_load_env_file(FABRIKANT_HOME / ENV_FILE_NAME)

# Data/config directory of the installation (own specs, templates). Default
# FABRIKANT_HOME: without FABRIKANT_DATA the factory behaves as before (spec resolution: ADR 0047).
DATA_DIR = Path(os.environ.get("FABRIKANT_DATA", FABRIKANT_HOME))
PROJECTS_DIR = DATA_DIR / "projects"  # primary (writable) spec folder
BUNDLED_PROJECTS_DIR = (
    FABRIKANT_HOME / "projects"
)  # lowest priority; the starter spec in `examples/` is only copied by `fabrikant init`
TEMPLATES_DIR = PACKAGE_DIR / "templates"  # bundled loop templates
USER_TEMPLATES_DIR = DATA_DIR / "templates"
RUNS_DIR = FABRIKANT_HOME / "runs"
WORKTREES_ENV = "FABRIKANT_WORKTREES"
XDG_STATE_DEFAULT = Path(".local") / "state"  # relative to $HOME (XDG Base Directory spec)
INSTALL_ID_HASH_LEN = 8


def install_id(home: Path) -> str:
    """Stable identifier of an installation (`<folder>-<hash>`): separates the worktrees of two
    checkouts whose projects have the same names (otherwise one cleans up the other's runs)."""
    resolved = home.resolve()
    digest = hashlib.sha256(str(resolved).encode()).hexdigest()[:INSTALL_ID_HASH_LEN]
    return f"{resolved.name}-{digest}"


def default_worktrees_dir(home: Path, env: Mapping[str, str]) -> Path:
    """Worktree root (ADR 0047, addendum 2026-11-03): `FABRIKANT_WORKTREES`, otherwise
    `$XDG_STATE_HOME/fabrikant/worktrees/<install_id>`.

    Deliberately outside every source checkout: IDEs/indexers/file watchers watching the
    repo would otherwise index every run checkout (including `.venv`). The path is outside
    `fabrikant/` anyway (OpenCode loads AGENTS.md from the workdir upwards)."""
    explicit = env.get(WORKTREES_ENV, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    state_home = env.get("XDG_STATE_HOME", "").strip()
    if state_home:
        base = Path(state_home).expanduser()
        if not base.is_absolute():  # XDG spec: absolute; relative → defensively anchored to $HOME
            base = user_home() / base
    else:
        base = user_home() / XDG_STATE_DEFAULT
    return base / "fabrikant" / "worktrees" / install_id(home)


WORKTREES_DIR = default_worktrees_dir(FABRIKANT_HOME, os.environ)
# Until 2026-11 worktrees lived in the repo (`<repo>/.fabrikant/worktrees`). Now only read and
# cleaned up, so paused runs (`needs_approval`) find their worktree on resume.
LEGACY_WORKTREES_DIR = FABRIKANT_HOME.parent / ".fabrikant" / "worktrees"
WEB_DIR = PACKAGE_DIR / "web"
STATE_DIR = FABRIKANT_HOME / "state"
# Spec resolution (ADR 0047): search-path env (colon-separated like PATH), spec file in the
# target repo, register of the target repos known via `fabrikant project add`.
PROJECTS_PATH_ENV = "FABRIKANT_PROJECTS_PATH"
TARGET_SPEC_RELPATH = Path(".fabrikant") / "fabrikant.yaml"
SPEC_GLOBS = ("*.fabrikant.yaml", "*.fabrikant.json")
TARGET_SPEC_RELPATHS = (TARGET_SPEC_RELPATH,)
REGISTRY_FILE = DATA_DIR / "state" / "registered-projects.json"
TEMPLATE_SUFFIX = ".loop.yaml"
#: Optional bundled-template field carrying its default retry policy (ADR 0036 amendment 2026-12-24).
TEMPLATE_RETRY_DEFAULT_KEY = "default_retry"
#: Internal expanded-spec map `loop name -> default policy`; survives expansion, not a user field.
TEMPLATE_RETRY_DEFAULTS_KEY = "_retry_defaults"
# Worktree lease (ADR 0028): a live lease must never expire while its run is running.
# Invariant: WORKTREE_LEASE_TIMEOUT_S > heartbeat interval + buffer.
# The cleanup holds the project-wide lock (`<project>.lock`) only for the short
# lease check/claim, never across the `repo_lock` acquisition in `remove_worktree`
# (which can block for up to ~600 s). Heartbeats of live runs therefore can never be
# blocked so long that a live lease expires; the timeout only has to exceed the
# heartbeat interval plus a buffer for a blocked write.
# 300 s > 30 s + buffer.
WORKTREE_LEASE_SUFFIX = ".lease"
WORKTREE_LEASE_HEARTBEAT_S = 30.0
WORKTREE_LEASE_TIMEOUT_S = 300.0
# Run liveness lease: every running run holds `<STATE_DIR>/run-leases/<project>/<run_id>.lease`
# and a heartbeat row in the store (`run_leases` table) with the worktree lease's heartbeat
# cadence and timeout, so a starting server/MCP process reaps only runs whose owner process
# is gone — also when owner and reaper share only the database, not this host (ADR 0075 stage 2).
RUN_LEASES_DIRNAME = "run-leases"

DEFAULT_PORT = 8321
PORT_ENV = "FABRIKANT_PORT"


def serve_port(explicit: int | None = None, env: Mapping[str, str] | None = None) -> int:
    """Port for `fabrikant serve`: `--port` wins, then `FABRIKANT_PORT`, then `DEFAULT_PORT`.

    An invalid `FABRIKANT_PORT` raises `ValueError` instead of being silently ignored."""
    if explicit is not None:
        return explicit
    raw = (os.environ if env is None else env).get(PORT_ENV, "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        port = -1
    if not 0 < port < 65536:
        raise ValueError(f"{PORT_ENV}={raw!r} is not a valid port (1-65535)")
    return port


# Exchange directory harness ↔ agent in the worktree (locally git-ignored): what the agent should read
# (brief, session plan) and what it delivers (e.g. audit report). The sandbox (ADR 0054) carries it
# into the container and back. What should stay on its side (working copies) is listed in
# `HARNESS_LOCAL_FILE` files (gitignore syntax, per directory). Harness-internal state does
# NOT belong here — the agent can change anything in it.
HARNESS_DIR = ".fabrikant-session"
# Harness-internal state (plan, snapshot, check-in) — NEVER at the agent: the sandbox carries
# HARNESS_DIR into the container and back, but this directory stays on the host.
HARNESS_PRIVATE_DIR = ".fabrikant-harness"
HARNESS_LOCAL_FILE = ".fabrikant-local"
DEFAULT_HOST = "127.0.0.1"  # NOSONAR # loopback bind default
#: The release that changes the defaults fabrikant announces with a warning today.
#: The templates, the spec schema, `fabrikant.env.example` and the docs name it in their own text.
NEXT_DEFAULTS_RELEASE = "0.6.0"
MAX_STEP_OUTPUT = 200_000  # chars kept per step in run records
# Agent conversation in the run log (through the run log port, ADR 0083): caps so that large
# prompts/texts do not blow up the log (full text stays in the session).
AGENT_LOG_PROMPT_CAP = 2000  # characters of the agent prompt (input)
AGENT_LOG_TEXT_CAP = 400  # characters per assistant message (text part)

PROTECTED_DEFAULT = ["main", "master"]
# Network retry (GitHub/GitLab API, git fetch/push) on transient errors (DNS flakes, resets): waits
# between the attempts. ~2 min in total — enough for typical Wi-Fi/DNS blips (netretry).
NET_RETRY_DELAYS_S: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0)
# GitHub API: upper bound for `per_page` on list endpoints (API limit).
GH_MAX_PER_PAGE = 100
# Alert dedup (notify): page size of the GitHub issue lookup (open issues
# with alert labels), capped at GH_MAX_PER_PAGE. The lookup paginates over
# all pages (up to ALERT_LOOKUP_MAX_PAGES) — one API call per page.
ALERT_OPEN_ISSUES_PAGE = GH_MAX_PER_PAGE
# Alert dedup (notify): fingerprint length in hex characters (16 = 64 bit;
# collision risk negligible for the few failure patterns per project/loop).
ALERT_FP_LEN = 16
# Alert dedup (notify): cap for the normalized error text in the fingerprint.
ALERT_REASON_CAP = 200
# Alert dedup (notify): rate-limit protection — after N pages the issue lookup is
# aborted (a duplicate issue is the cheaper error compared to an
# exhausted API budget). 50 × ALERT_OPEN_ISSUES_PAGE (100) = 5000 issues.
ALERT_LOOKUP_MAX_PAGES = 50
# Alert (notify): redact log_tail pattern-based before sending (ADR 0026).
ALERT_LOG_REDACTION = True
# Operator-defined redaction patterns for alert texts (secrets.redact_alert_text): one regex per
# line or `;`-separated; every match is replaced with `[REDACTED]` before an alert is posted
# (e.g. the operator's own subdomain). Invalid patterns are skipped with a warning.
REDACT_PATTERNS_ENV = "FABRIKANT_REDACT_PATTERNS"
# Process logging (fabrikant.logsetup, ADR 0091 decision 6): root level and `json`/`text` format on stderr.
LOG_LEVEL_ENV = "FABRIKANT_LOG_LEVEL"
LOG_FORMAT_ENV = "FABRIKANT_LOG_FORMAT"
# Orchestrator kill-switch (fabrikant.observability_live, ADR 0091 decision 5): `off`, `pause` or `stop`.
KILL_SWITCH_ENV = "FABRIKANT_KILL_SWITCH"
# Shell-step progress sampling (fabrikant.step_progress, #673): seconds between samples; 0 = disabled (default).
STEP_PROGRESS_INTERVAL_ENV = "FABRIKANT_STEP_PROGRESS_INTERVAL"
DEFAULT_STEP_PROGRESS_INTERVAL_S = 0.0
# Shell-step idle timeout (fabrikant.step_progress, #675): CPU rate at or below this many CPU-seconds per
# wall second counts as near idle; the SIGTERM grace period before the process group is killed.
STEP_IDLE_CPU_THRESHOLD_ENV = "FABRIKANT_STEP_IDLE_CPU_THRESHOLD"
DEFAULT_STEP_IDLE_CPU_THRESHOLD = 0.05
STEP_IDLE_GRACE_ENV = "FABRIKANT_STEP_IDLE_GRACE"
DEFAULT_STEP_IDLE_GRACE_S = 5.0
# git_push decision requests (fabrikant.decisions.git_push): cap of patch and message together in characters.
GIT_PUSH_MAX_CHARS_ENV = "FABRIKANT_GIT_PUSH_MAX_CHARS"
DEFAULT_GIT_PUSH_MAX_CHARS = 200_000


def _configured_nonnegative_float(env: str, default: float, *, environ: Mapping[str, str] | None = None) -> float:
    """Parse an optional finite non-negative configuration float, warning and falling back on invalid values."""
    raw = (os.environ if environ is None else environ).get(env, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        _logger.warning("%s", t("config.number_invalid", env=env, value=raw))
        return default
    return value


def configured_step_idle_cpu_threshold(environ: Mapping[str, str] | None = None) -> float:
    """CPU rate (CPU-seconds per wall second) at or below which a shell step counts as near idle (#675)."""
    return _configured_nonnegative_float(STEP_IDLE_CPU_THRESHOLD_ENV, DEFAULT_STEP_IDLE_CPU_THRESHOLD, environ=environ)


def configured_step_idle_grace(environ: Mapping[str, str] | None = None) -> float:
    """Seconds between SIGTERM and SIGKILL when a shell step is ended by its idle rule (#675)."""
    return _configured_nonnegative_float(STEP_IDLE_GRACE_ENV, DEFAULT_STEP_IDLE_GRACE_S, environ=environ)


def configured_step_progress_interval(environ: Mapping[str, str] | None = None) -> float:
    """Sampling interval in seconds of shell-step progress (``FABRIKANT_STEP_PROGRESS_INTERVAL``).

    Unset/empty or ``0`` disables sampling (the default, unchanged behaviour). An invalid value logs a
    warning naming the setting and keeps sampling off instead of failing a run."""
    raw = (os.environ if environ is None else environ).get(STEP_PROGRESS_INTERVAL_ENV, "").strip()
    if not raw:
        return DEFAULT_STEP_PROGRESS_INTERVAL_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        _logger.warning("%s", t("config.step_progress_interval_invalid", env=STEP_PROGRESS_INTERVAL_ENV, value=raw))
        return DEFAULT_STEP_PROGRESS_INTERVAL_S
    return value


def configured_git_push_max_chars(environ: Mapping[str, str] | None = None) -> int:
    """Character cap of a ``git_push`` request's patch and message together (``FABRIKANT_GIT_PUSH_MAX_CHARS``).

    Unset/empty → :data:`DEFAULT_GIT_PUSH_MAX_CHARS`. Anything but a positive whole number logs a warning
    naming the setting and keeps the default cap instead of lifting or changing it."""
    raw = (os.environ if environ is None else environ).get(GIT_PUSH_MAX_CHARS_ENV, "").strip()
    if not raw:
        return DEFAULT_GIT_PUSH_MAX_CHARS
    if re.fullmatch(r"[0-9]+", raw) and int(raw) > 0:
        return int(raw)
    _logger.warning(
        "%s",
        t(
            "config.git_push_max_chars_invalid",
            env=GIT_PUSH_MAX_CHARS_ENV,
            value=raw,
            default=DEFAULT_GIT_PUSH_MAX_CHARS,
        ),
    )
    return DEFAULT_GIT_PUSH_MAX_CHARS


STEP_TYPES = (
    "shell",
    "git",
    "pr",
    "agent",
    "report",
    "http",
    "llm",
    "notify",
    "state",
    "verify",
    "review",
    "pr_review",
    "pr_merge",
    "issue",
    "human_gate",
    "alert_route",
    "escalation",
    "ci_run",
)
TRIGGER_TYPES = ("manual", "cron", "on_file", "on_issue", "on_pr", "on_webhook", "on_alert", "on_slack")
# Polling trigger with `poll` interval (seconds, finite number >= 0); on_alert: only `source: datadog` polls.
POLL_TRIGGER_TYPES = ("on_issue", "on_pr", "on_alert", "on_slack")
# Wall time after the tick start from which the remaining trigger polls of a tick wait for the next tick, where they
# come first (#389): one slow repository cannot hold back the next cron evaluation. The per-poll Datadog budget
# shares this value, not the window: its clock starts at each poll and is checked only before a monitor, so a poll
# that starts late in a tick can overrun the tick budget by up to this value plus one HTTP request (`HTTP_TIMEOUT_S`).
POLL_BUDGET_S = 20
# on_slack (ADR 0040): defaults of the optional trigger fields `max_pages` and `max_alert_chars`.
SLACK_DEFAULT_MAX_PAGES = 20  # conversations.history pages per channel and poll (HISTORY_LIMIT messages each)
SLACK_DEFAULT_MAX_ALERT_CHARS = 4000  # longer `alert_text` is truncated with a marker
# on_pr: allowed PR states for the `states` filter (GitHub API values).
PR_STATES = ("open", "closed")
# on_pr `reconcile: head`: reconcile per head SHA instead of per PR (ADR 0023) —
# every new push fires exactly once, even after a discarded trigger/restart.
RECONCILE_PER_HEAD = "head"
# on_pr `reconcile: updated`: reconcile per observed PR state (`updated_at` at poll time; push, comment,
# review, label all bump it) — one run per observed snapshot, also across a restart. Several changes between
# two polls collapse into the latest `updated_at`: one run, not one per change.
RECONCILE_PER_UPDATE = "updated"
RECONCILE_MODES = (RECONCILE_PER_HEAD, RECONCILE_PER_UPDATE)
# Step types that need the project's git worktree (checkout, commit,
# agent edits, diff from the worktree). Loops with `worktree: false` must
# not contain them (ADR 0020).
WORKTREE_STEP_TYPES = ("git", "pr", "agent", "review", "pr_review")
# Workdir for loops without worktree: empty directory per run (ADR 0020).
SCRATCH_DIR = STATE_DIR / "scratch"

# Run store (ADR 0034): the SQL store is the only backend (the JSON backend was removed, #62).
# A leftover `FABRIKANT_RUN_STORE` or `FABRIKANT_SESSIONLOG` fails at startup instead of pretending
# an empty history.
RUN_STORE_ENV = "FABRIKANT_RUN_STORE"
SESSIONLOG_ENV = "FABRIKANT_SESSIONLOG"
# Removed variable → its rejection text for a leftover value (each points at `fabrikant migrate-runs`).
REMOVED_RUN_STORE_ENVS: dict[str, Callable[[str], str]] = {
    RUN_STORE_ENV: lambda value: t("config.run_store_env_removed", env=RUN_STORE_ENV, value=value),
    SESSIONLOG_ENV: lambda value: t("config.sessionlog_env_removed", env=SESSIONLOG_ENV, value=value),
}
DB_URL_ENV = "FABRIKANT_DB_URL"
DB_FILENAME = "fabrikant.db"
# SQLite: wait this long (ms) for a write lock of another process instead of failing immediately.
SQLITE_BUSY_TIMEOUT_MS = 10_000


def reject_run_store_env() -> None:
    """Fail when a removed run-store variable (``REMOVED_RUN_STORE_ENVS``) is still set (#62).

    Any non-blank value fails — including ``FABRIKANT_RUN_STORE=sql`` (the default, so setting it is
    redundant) — with a pointer to ``fabrikant migrate-runs`` for history that was never imported.
    The CLI exempts that command: the escape hatch the hint points at must not be blocked by the guard."""
    for env, rejection in REMOVED_RUN_STORE_ENVS.items():
        value = os.environ.get(env, "").strip()
        if value:
            raise ValueError(rejection(value))


def db_url() -> str:
    """SQLAlchemy URL of the SQL run store: ``FABRIKANT_DB_URL`` or SQLite in the state dir."""
    return os.environ.get(DB_URL_ENV) or f"sqlite:///{STATE_DIR / DB_FILENAME}"


def runs_archive_dir() -> Path:
    """Archive for imported run JSON (ADR 0034 no. 8): ``state/runs-archive`` (layout like ``runs/``)."""
    return STATE_DIR / "runs-archive"


# Escalation to a human (ADR 0059). Same values as in SCRIPTS_DIR/pr-status.py
# (host script without package import; tests/test_escalation.py checks they match).
HUMAN_LABEL = "needs human"
ESCALATION_KINDS = ("blocked", "stalled", "exhausted", "scope", "access")

# human_gate defaults (ADR 0010): diff heuristics for the criticality check.
# ADR paths: touch → always human approval (critical decision).

HUMAN_GATE_ADR_PATHS = ["docs/adr"]
HUMAN_GATE_MAX_FILES = 40  # more changed files → critical (large refactoring)
HUMAN_GATE_MAX_LINES = 1500  # more +/- lines → critical
HUMAN_GATE_KEYWORDS = [
    "gdpr",
    "datenschutz",
    "data loss",
    "datenverlust",
    "drop table",
    "truncate",
    "migration",
    "irreversib",
    "krypto",
    "secret rotation",
]

# Parallel runs per project (ADR 0028); overridable via `max_parallel` in the spec.
DEFAULT_MAX_PARALLEL = 3
PAUSED_GROUP_RECHECK_SECONDS = 5.0  # approval decisions can arrive from another process
# A queued run retries an unreadable run store with doubling waits, then gives up.
CLAIM_STORE_RETRY_SECONDS = 5.0
CLAIM_STORE_RETRY_MAX_SECONDS = 60.0
CLAIM_STORE_MAX_ATTEMPTS = 10
DEFAULT_WORKERS = 4  # Worker pool size for trigger runs, overridable via FABRIKANT_WORKERS


def configured_workers() -> int:
    """Configured worker pool size (FABRIKANT_WORKERS, default :data:`DEFAULT_WORKERS`)."""
    return int(os.environ.get("FABRIKANT_WORKERS", str(DEFAULT_WORKERS)))


DEFAULT_SYSTEM_WORKERS = (
    2  # Concurrency cap of the system lane (`lane: system`), overridable via FABRIKANT_SYSTEM_WORKERS
)
# Launcher shutdown: wait this long for running system-lane work (queued work is dropped). Clearly shorter than the
# pod's grace period (Helm `terminationGracePeriodSeconds`, default 30 s) so killing the step process groups
# afterwards still happens before SIGKILL; tests/test_system_lane.py checks the margin.
SYSTEM_LANE_DRAIN_S = 20.0
SHUTDOWN_KILL_MARGIN_S = 10.0  # grace period left after the drain for killing step processes and exiting
SYSTEM_LANE_STEP_TIMEOUT_S = 120  # default timeout of shell steps in `lane: system` loops (shell default: 600)


def configured_system_workers() -> int:
    """Concurrency cap of the system lane (FABRIKANT_SYSTEM_WORKERS, default :data:`DEFAULT_SYSTEM_WORKERS`)."""
    return int(os.environ.get("FABRIKANT_SYSTEM_WORKERS", str(DEFAULT_SYSTEM_WORKERS)))


LAUNCHER_ENV = "FABRIKANT_LAUNCHER"
DEFAULT_LAUNCHER = "inprocess"  # Execution substrate for runs (launcher.registry)


def configured_launcher() -> str:
    """Configured run-launcher substrate (FABRIKANT_LAUNCHER, default :data:`DEFAULT_LAUNCHER`).

    An empty value counts as unset. The valid names are provided by
    :func:`fabrikant.launcher.registry.known_launchers`."""
    return os.environ.get(LAUNCHER_ENV, "").strip() or DEFAULT_LAUNCHER


EXECUTION_ENV = "FABRIKANT_EXECUTION"
EXECUTION_INPROCESS = "inprocess"  # server executes runs in its own process (default, unchanged)
EXECUTION_DISPATCHER = "dispatcher"  # server only enqueues runs; `fabrikant dispatch` executes them
DEFAULT_EXECUTION = EXECUTION_INPROCESS
EXECUTION_MODES = frozenset({EXECUTION_INPROCESS, EXECUTION_DISPATCHER})


def configured_execution(environ: Mapping[str, str] | None = None) -> str:
    """Where runs execute (FABRIKANT_EXECUTION, default :data:`DEFAULT_EXECUTION`).

    ``inprocess``: the server executes runs itself (unchanged behaviour). ``dispatcher``: the server only
    enqueues run requests into the run store; a separate ``fabrikant dispatch`` process claims and executes them.
    Empty/unset counts as the default; any other value raises :class:`ValueError`."""
    raw = (os.environ if environ is None else environ).get(EXECUTION_ENV, "").strip().lower()
    if not raw:
        return DEFAULT_EXECUTION
    if raw not in EXECUTION_MODES:
        raise ValueError(t("config.execution_invalid", env=EXECUTION_ENV, value=raw))
    return raw


def execution_is_dispatcher() -> bool:
    """True when the server only enqueues runs and a dispatcher process executes them."""
    return configured_execution() == EXECUTION_DISPATCHER


TRIGGERS_ENV = "FABRIKANT_TRIGGERS"
TRIGGERS_ACTIVE = "active"  # scheduler triggers fire and poll as usual (default)
TRIGGERS_PAUSED = "paused"  # server-wide: no trigger fires or polls; manual runs stay allowed
DEFAULT_TRIGGERS = TRIGGERS_ACTIVE
TRIGGER_MODES = frozenset({TRIGGERS_ACTIVE, TRIGGERS_PAUSED})


def configured_triggers(environ: Mapping[str, str] | None = None) -> str:
    """Server-wide trigger switch (FABRIKANT_TRIGGERS, default :data:`DEFAULT_TRIGGERS`).

    ``paused`` keeps the scheduler from firing or polling any trigger (and discards queued trigger runs),
    while manual runs stay allowed — useful for migrations and restores next to another instance. Empty/unset
    counts as the default; any other value raises :class:`ValueError`."""
    raw = (os.environ if environ is None else environ).get(TRIGGERS_ENV, "").strip().lower()
    if not raw:
        return DEFAULT_TRIGGERS
    if raw not in TRIGGER_MODES:
        raise ValueError(t("config.triggers_invalid", env=TRIGGERS_ENV, value=raw))
    return raw


def triggers_paused() -> bool:
    """True when all triggers are paused server-wide (``FABRIKANT_TRIGGERS=paused``)."""
    return configured_triggers() == TRIGGERS_PAUSED


DISPATCH_POLL_INTERVAL_ENV = "FABRIKANT_DISPATCH_POLL_INTERVAL"
DEFAULT_DISPATCH_POLL_INTERVAL_S = 5.0


def configured_dispatch_poll_interval(environ: Mapping[str, str] | None = None) -> float:
    """Poll interval in seconds of ``fabrikant dispatch`` (FABRIKANT_DISPATCH_POLL_INTERVAL).

    Empty/unset → :data:`DEFAULT_DISPATCH_POLL_INTERVAL_S`. Anything but a finite positive number raises
    :class:`ValueError` instead of spinning or silently falling back."""
    raw = (os.environ if environ is None else environ).get(DISPATCH_POLL_INTERVAL_ENV, "").strip()
    if not raw:
        return DEFAULT_DISPATCH_POLL_INTERVAL_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise ValueError(t("config.dispatch_poll_interval_invalid", env=DISPATCH_POLL_INTERVAL_ENV, value=raw))
    return value


CHAT_CONTEXT_TOKENS_ENV = "FABRIKANT_CHAT_CONTEXT_TOKENS"
DEFAULT_CHAT_CONTEXT_TOKENS = 8000


def configured_chat_context_tokens(environ: Mapping[str, str] | None = None) -> int:
    """Token budget of a chat session's replayed turns (``FABRIKANT_CHAT_CONTEXT_TOKENS``); ``0`` replays none.

    An invalid value logs a warning naming the setting and keeps the default instead of failing the chat."""
    raw = (os.environ if environ is None else environ).get(CHAT_CONTEXT_TOKENS_ENV, "").strip()
    if not raw:
        return DEFAULT_CHAT_CONTEXT_TOKENS
    if raw.isascii() and raw.isdigit():
        return int(raw)
    _logger.warning(
        "%s",
        t("config.chat_context_tokens_invalid", env=CHAT_CONTEXT_TOKENS_ENV, value=raw, d=DEFAULT_CHAT_CONTEXT_TOKENS),
    )
    return DEFAULT_CHAT_CONTEXT_TOKENS


# Variables that bind a run to an issue/PR (dedup: one active run per loop + reference).
DEDUPE_VARS = ("issue_number", "pr_number")

_log_lock = threading.Lock()


def utcnow() -> datetime:
    return datetime.now(UTC)


def now_id() -> str:
    # uuid suffix (full uuid4, 128 bit): two runs in the same
    # second (e.g. parallel triggers) must not write to the same
    # run file. 6 hex digits were not enough (birthday paradox:
    # ~11 % collision at 2000 calls).
    return utcnow().strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex


def new_run_id(loop: str) -> str:
    """Compose the id of a newly started run for ``loop``.

    The single place defining the run-id format: timestamp, unique suffix, loop name.
    Every start path mints new run ids through this helper.
    """
    return f"{now_id()}-{loop}"


# --- Registry of environment variables (#105) ------------------------------------------------------
# Every FABRIKANT_* variable the code reads is listed here: tests/test_env_registry.py fails otherwise,
# and the table in docs/configuration.md is generated from this list. The registry describes; reading
# stays where the variable is used.


class EnvArea(StrEnum):
    """Topic of a variable: the section it appears in."""

    GENERAL = "Installation and paths"
    SERVER = "Server, authentication and API"
    RUNS = "Runs and run store"
    AGENTS = "Agent backends"
    LLM = "LLM providers"
    SANDBOX = "Agent sandbox and egress proxy"
    HOSTING = "Code hosting"


@dataclass(frozen=True)
class EnvVar:
    """One environment variable, or a family of them when the name holds ``<NAME>``."""

    name: str
    area: EnvArea
    description: str
    default: str = ""  # as shown in the docs; "" = unset
    secret: bool = False  # may hold a credential: never print or log the value
    internal: bool = False  # set by fabrikant itself or by its tests, not by an operator

    def matches(self, name: str) -> bool:
        """True if the concrete variable ``name`` is this entry."""
        pattern = re.escape(self.name).replace("<NAME>", "[A-Z0-9_]+")
        return re.fullmatch(pattern, name) is not None


def find_env_var(name: str) -> EnvVar | None:
    """Registry entry for a concrete name; an exact entry wins over a ``<NAME>`` family."""
    exact = next((v for v in ENV_VARS if v.name == name), None)
    return exact or next((v for v in ENV_VARS if v.matches(name)), None)


_G, _S, _R, _A, _L, _X, _H = EnvArea
ENV_VARS: tuple[EnvVar, ...] = (
    EnvVar(
        "FABRIKANT_HOME",
        _G,
        "Home of runs and state. Unset: the current directory if it holds `fabrikant.env`, the checkout, or the XDG data directory",
    ),
    EnvVar("FABRIKANT_DATA", _G, "Data directory for own specs and templates", "`FABRIKANT_HOME`"),
    EnvVar("FABRIKANT_PROJECTS_PATH", _G, "Extra spec search path, colon-separated"),
    EnvVar(
        "FABRIKANT_WORKTREES", _G, "Root of the run worktrees", "`$XDG_STATE_HOME/fabrikant/worktrees/<installation>`"
    ),
    EnvVar(
        "FABRIKANT_LANG",
        _G,
        "Language of user-facing CLI and server messages: `en` or `de` "
        "(model prompts, system prompts and MCP instructions stay English)",
        "`en`",
    ),
    EnvVar("FABRIKANT_PROFILE", _G, "Deployment profile: `homelab` or `cloud` (`--profile` wins)", "`homelab`"),
    EnvVar(
        "FABRIKANT_LOG_LEVEL", _G, "Level of the process log on stderr (`DEBUG`, `INFO`, `WARNING`, `ERROR`)", "`INFO`"
    ),
    EnvVar(
        "FABRIKANT_LOG_FORMAT",
        _G,
        "Format of the process log on stderr: `json` (one event per line) or `text`",
        "`json`",
    ),
    EnvVar(
        "FABRIKANT_KILL_SWITCH",
        _G,
        "Orchestrator kill-switch on the error rate of the alert tail: `off`, `pause` (new runs held back "
        "until it re-arms) or `stop` (held back until restart)",
        "`off`",
    ),
    EnvVar(
        "FABRIKANT_STEP_PROGRESS_INTERVAL",
        _G,
        "Seconds between shell-step progress samples (output activity bytes/age and CPU rate, issue #673); "
        "`0` disables sampling",
        "`0`",
    ),
    EnvVar(
        "FABRIKANT_STEP_IDLE_CPU_THRESHOLD",
        _G,
        "CPU-seconds per wall second at or below which a shell step with `stale_after` counts as near idle (issue #675)",
        "`0.05`",
    ),
    EnvVar(
        "FABRIKANT_STEP_IDLE_GRACE",
        _G,
        "Seconds between SIGTERM and SIGKILL when a shell step's `stale_after` idle rule ends it (issue #675)",
        "`5`",
    ),
    EnvVar(
        "FABRIKANT_TRIGGERS",
        _G,
        "Server-wide trigger switch: `active` or `paused` (no trigger fires or polls and queued trigger runs are "
        "discarded; manual runs stay allowed) — useful for migrations and restores next to another instance",
        "`active`",
    ),
    EnvVar("FABRIKANT_PORT", _S, "Port of `fabrikant serve` (`--port` wins)", "`8321`"),
    EnvVar(
        "FABRIKANT_HOST",
        _S,
        "Bind address of `fabrikant serve` (`--host` wins); other than loopback needs `FABRIKANT_AUTH`",
        "`127.0.0.1`",
    ),
    EnvVar(
        "FABRIKANT_URL",
        _S,
        "Base URL of the running API, used by the relay dispatcher and as the default for "
        "`FABRIKANT_MEMORY_GATEWAY_SERVER_URL`; not used for links to the web UI",
        "`http://127.0.0.1:8321`",
    ),
    EnvVar(
        "FABRIKANT_PUBLIC_URL",
        _S,
        "Public base URL of the web UI; when set, links to a decision request in comments on PRs and issues "
        "(escalations), CLI output and MCP results use it, otherwise comments name the request id and chat links "
        "are relative",
    ),
    EnvVar("FABRIKANT_AUTH", _S, "Login mode: `none`, `local` or `oidc`", "`none`"),
    EnvVar("FABRIKANT_TOKEN", _S, "Bearer token for the writing API routes", secret=True),
    EnvVar("FABRIKANT_SESSION_TTL", _S, "Lifetime of a login session in seconds (at least 60)", "`28800`"),
    EnvVar(
        "FABRIKANT_COOKIE_NAME",
        _S,
        "Name of the session cookie (cookie-token characters only; a `__Host-` or `__Secure-` name needs `FABRIKANT_COOKIE_SECURE=1`); "
        f"with secure cookies the default becomes `__Host-fabrikant_session` in {NEXT_DEFAULTS_RELEASE}",
        "`fabrikant_session`",
    ),
    EnvVar("FABRIKANT_COOKIE_SECURE", _S, "`1` marks the session cookie `Secure` (behind TLS)"),
    EnvVar(
        "FABRIKANT_GIT_PUSH_MAX_CHARS",
        _S,
        "Character cap of a `git_push` decision request's patch and message together (positive whole number; "
        "larger values mean larger stored requests and a larger diff to approve)",
        "`200000`",
    ),
    EnvVar("FABRIKANT_OIDC_ISSUER", _S, "OIDC issuer URL (required for `oidc`)"),
    EnvVar("FABRIKANT_OIDC_CLIENT_ID", _S, "OIDC client ID (required for `oidc`)"),
    EnvVar("FABRIKANT_OIDC_CLIENT_SECRET", _S, "OIDC client secret (required for `oidc`)", secret=True),
    EnvVar("FABRIKANT_OIDC_REDIRECT_URI", _S, "OIDC redirect URI (required for `oidc`)"),
    EnvVar("FABRIKANT_OIDC_ROLE_MAP", _S, "`group=role,...` (required for `oidc`)"),
    EnvVar("FABRIKANT_OIDC_SCOPES", _S, "Requested OIDC scopes", "`openid profile email`"),
    EnvVar("FABRIKANT_OIDC_GROUPS_CLAIM", _S, "ID token claim that holds the groups", "`groups`"),
    EnvVar(
        "FABRIKANT_OIDC_USERNAME_CLAIM",
        _S,
        "ID token claim used as the user name first (e.g. `cognito:username`); unset: `preferred_username`, `email`, `sub`",
    ),
    EnvVar(
        "FABRIKANT_WEBHOOK_ORIGIN",
        _S,
        "Origin (`https://host`) of a tunnel that may call the webhook routes; unset: off",
    ),
    EnvVar(
        "FABRIKANT_DB_URL",
        _R,
        "SQLAlchemy URL of the SQL run store (the only backend, #62); may contain a password",
        "SQLite under the state directory",
        secret=True,
    ),
    EnvVar(
        "FABRIKANT_SECRET_KEY",
        _R,
        "Key that encrypts stored connection secrets",
        "a key file under the state directory",
        secret=True,
    ),
    EnvVar(
        "FABRIKANT_WORKERS",
        _R,
        "Worker pool size for trigger runs (loops with `lane: system` use the system lane instead)",
        "`4`",
    ),
    EnvVar(
        "FABRIKANT_SYSTEM_WORKERS",
        _R,
        "Concurrency cap of the system lane: trigger runs of `lane: system` loops beyond it wait in the lane's "
        "own queue, never in the worker pool",
        "`2`",
    ),
    EnvVar("FABRIKANT_LAUNCHER", _R, "Substrate that executes runs: `inprocess` or `k8s-job`", "`inprocess`"),
    EnvVar(
        "FABRIKANT_EXECUTION",
        _R,
        "Where runs execute: `inprocess` (the server executes them) or `dispatcher` (the server only enqueues "
        "them into the run store; `fabrikant dispatch` claims and executes them)",
        "`inprocess`",
    ),
    EnvVar(
        "FABRIKANT_DISPATCH_POLL_INTERVAL",
        _R,
        "Poll interval in seconds of `fabrikant dispatch` (queued runs are claimed and started within one interval)",
        "`5`",
    ),
    EnvVar(
        "FABRIKANT_CHECKPOINT_STORE",
        _R,
        "Store of durable run artifacts (ADR 0082; ADR 0075 / #141): checkpoints, workspace bundles and agent "
        "state; `directory` (files next to the run logs) or `database` (chunks in the run store); an installation "
        "setting, never a spec's; a paused run's artifacts are deleted on reject/cancel and by the scheduler's "
        "periodic orphan sweep once the run is terminal",
        "`database` on Kubernetes, else `directory`",
    ),
    EnvVar(
        "FABRIKANT_CHECKPOINT_DIR",
        _R,
        "Root of the `directory` run-artifact store (on Kubernetes: a ReadWriteMany volume every run job mounts)",
        "the runs directory",
    ),
    EnvVar(
        "FABRIKANT_RUN_LOG_STORE",
        _R,
        "Store of the run logs (ADR 0083): `file` (files next to the run store) or `database` (chunks in the run "
        "store); an installation setting, never a spec's. With `database`, a run without a database log falls "
        "back to its legacy file at the `file` store location (where the file is reachable), and its first "
        "append seeds the database from that file once (#533)",
        "`database` on Kubernetes, else `file`",
    ),
    EnvVar(
        "FABRIKANT_RUN_LOG_DIR",
        _R,
        "Root of the `file` run log store (on Kubernetes: a ReadWriteMany volume every run job mounts); also the "
        "legacy-file fallback location under the `database` store",
        "the runs directory",
    ),
    EnvVar(
        "FABRIKANT_STALE_HOURS",
        _R,
        "A run still `running` after this many hours since its last start/resume ends as `error`",
        "`6`",
    ),
    EnvVar(
        "FABRIKANT_RUN_ID",
        _R,
        "Id of the current run, set by fabrikant in every shell step's env and every one-shot CLI agent "
        "step's env on the host and in the sandbox/step pod (a step's own `env:` wins; the shared `opencode "
        "serve` backend gets it in the prompt instead); `pr-status.py review-check`/`post-review` match the "
        "review marker's `run=` against it (#608, #623)",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_MCP_READONLY",
        _R,
        "Truthy: the MCP server offers no writing tools (the hosted endpoint: to no caller, whatever their role)",
    ),
    EnvVar(
        "FABRIKANT_MCP_HTTP",
        _S,
        "Truthy: `fabrikant serve` also serves the hosted MCP endpoint `/api/mcp` (per-user API tokens, ADR 0064); "
        "refused with `FABRIKANT_AUTH=none`",
    ),
    EnvVar(
        "FABRIKANT_MCP_ALLOW_APPROVALS",
        _R,
        "Deprecated, no effect: agents never decide run gates (ADR 0078); accepted with a warning",
    ),
    EnvVar("FABRIKANT_MCP_ALLOW_SPEC_WRITE", _R, "Truthy: MCP clients may create `spec_change` decision requests"),
    EnvVar(
        "FABRIKANT_REDACT_PATTERNS",
        _R,
        "Extra redaction patterns for alert texts (slack/webhook/issue): one regex per line or `;`-separated; "
        "matches are replaced with `[REDACTED]` before an alert is posted (e.g. own subdomains)",
    ),
    EnvVar("FABRIKANT_AGENT_BACKEND", _A, "Agent backend when a step names none"),
    EnvVar("FABRIKANT_AGENT_ENDPOINT", _A, "Endpoint of the agent server (opencode)"),
    EnvVar("FABRIKANT_AGENT_MODEL", _A, "Model when a step names none"),
    EnvVar("FABRIKANT_AGENT_USERNAME", _A, "User name for the agent server"),
    EnvVar("FABRIKANT_AGENT_PASSWORD", _A, "Password for the agent server", secret=True),
    EnvVar(
        "FABRIKANT_AGENT_STALE_AFTER",
        _A,
        "Seconds without progress before a session counts as stale (`stale_after` of the step wins)",
        "`900`",
    ),
    EnvVar("FABRIKANT_AGENT_ENV_EXTRA", _A, "Comma-separated names of further variables passed to agent processes"),
    EnvVar(
        "FABRIKANT_CODEX_SANDBOX",
        _A,
        "Sandbox mode of the `codex` CLI (`sandbox` of the step wins)",
        "`workspace-write`",
    ),
    EnvVar("FABRIKANT_COPILOT_TOOLS", _A, "Tools the `copilot` CLI may use (`tools` of the step wins)"),
    EnvVar("FABRIKANT_FETCH_DETECTORS", _A, "Comma-separated injection detectors of `fabrikant fetch`", "`regex`"),
    EnvVar("FABRIKANT_LLM_PROVIDERS", _L, "Comma-separated names of the LLM providers"),
    EnvVar("FABRIKANT_LLM_<NAME>_URL", _L, "Endpoint of an HTTP provider"),
    EnvVar("FABRIKANT_LLM_<NAME>_CLI", _L, "Command-line provider instead of a URL"),
    EnvVar("FABRIKANT_LLM_<NAME>_MODEL", _L, "Model of the provider"),
    EnvVar("FABRIKANT_LLM_<NAME>_KEY", _L, "API key of an HTTP provider", secret=True),
    EnvVar(
        "FABRIKANT_LLM_<NAME>_SUBSCRIPTION",
        _L,
        "Any value declares the connection's opencode account a subscription (Go) login — the "
        "sandboxed opencode backend records runs on a built-in `opencode` connection as "
        "`subscription` billing (the sandbox has no opencode login of its own)",
    ),
    EnvVar("FABRIKANT_LLM_URL", _L, "Single unnamed provider: endpoint (older form)"),
    EnvVar("FABRIKANT_LLM_MODEL", _L, "Single unnamed provider: model"),
    EnvVar("FABRIKANT_LLM_KEY", _L, "Single unnamed provider: API key", secret=True),
    EnvVar(
        "FABRIKANT_CHAT_CONTEXT_TOKENS",
        _L,
        "Token budget (estimated) of the earlier turns a chat request sends to the model: the newest that fit; `0` "
        "sends none",
        "`8000`",
    ),
    EnvVar(
        "FABRIKANT_CHAT_MCP_URL",
        _L,
        "Base URL of the chat MCP endpoint's own listener as the chat sandbox reaches it (CLI providers' tools; needs "
        "authentication)",
    ),
    EnvVar(
        "FABRIKANT_CHAT_MCP_LISTEN",
        _L,
        "`host:port` of the chat MCP endpoint's own listener (only `POST /api/chat/mcp`), for the chat containers' "
        "network; needs authentication",
    ),
    EnvVar(
        "FABRIKANT_CHAT_MCP_TLS_CERT",
        _L,
        "PEM file with the chat MCP listener's certificate (chain): it then speaks TLS and `FABRIKANT_CHAT_MCP_URL` must "
        "be `https://`; a renewed file is picked up without a restart",
    ),
    EnvVar(
        "FABRIKANT_CHAT_MCP_TLS_KEY", _L, "PEM file with the private key of `FABRIKANT_CHAT_MCP_TLS_CERT`", secret=True
    ),
    EnvVar(
        "FABRIKANT_CHAT_MCP_CA",
        _L,
        "PEM file with the CA that signed the chat MCP listener's certificate; handed to the chat containers, which "
        "trust it besides their own list (unset: only publicly trusted certificates)",
    ),
    EnvVar(
        "FABRIKANT_MEMORY_GATEWAY_TOKEN",
        _L,
        "Credential of the memory gateway (ADR 0095): enables `POST /api/memory-gateway` and a run token per agent "
        "session; unset: agents cannot read memory during a run",
        secret=True,
    ),
    EnvVar(
        "FABRIKANT_MEMORY_GATEWAY_SERVER_URL",
        _L,
        "Memory gateway service: base URL of the fabrikant server it forwards reads to",
        "`FABRIKANT_URL`",
    ),
    EnvVar(
        "FABRIKANT_MEMORY_GATEWAY_LISTEN",
        _L,
        "Memory gateway service (`fabrikant memory-gateway serve`): `host:port` it listens on",
    ),
    EnvVar(
        "FABRIKANT_MEMORY_GATEWAY_URL",
        _L,
        "Base URL of the memory gateway service as the engine reaches it, for registering session id -> run token "
        "(#632) and registering it as the opencode session's remote MCP server (`<url>/mcp`, #670); the sandbox uses "
        "the same URL, so it must be reachable from there too",
    ),
    EnvVar("FABRIKANT_SANDBOX", _X, "`1`, `true`, `yes` or `on`: agents and sandboxed steps run in containers", "off"),
    EnvVar(
        "FABRIKANT_SANDBOX_RUNTIME",
        _X,
        "Where sandboxed executions run: `docker` or `kubernetes` (needs `FABRIKANT_SANDBOX=1`)",
        "`docker`",
    ),
    EnvVar("FABRIKANT_K8S_NAMESPACE", _X, "Kubernetes runtime: namespace of the execution pods (required)"),
    EnvVar(
        "FABRIKANT_K8S_CONTEXT", _X, "Kubernetes runtime: kubeconfig context", "in-cluster, else the current context"
    ),
    EnvVar(
        "FABRIKANT_K8S_PROXY_URL", _X, "Kubernetes runtime: egress proxy `http://host:port` (required with isolation)"
    ),
    EnvVar(
        "FABRIKANT_K8S_NETWORK_ISOLATION",
        _X,
        "Kubernetes runtime: `required` (isolation gate and proxy) or `off` (clusters without NetworkPolicies)",
        "`required`",
    ),
    EnvVar(
        "FABRIKANT_NETCHECK_UNREACHABLE",
        _X,
        "Isolation gate of a chat pod: `host:port` (the step proxy) that must be unreachable, set in its pod spec",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_NETCHECK_MCP",
        _X,
        "Isolation gate of a chat pod: the chat MCP URL that must answer through the chat proxy, set in its pod spec",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_NETCHECK_MCP_CA",
        _X,
        "Isolation gate of a chat pod: PEM of the CA an https chat MCP URL is verified with, set in its pod spec",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_NETCHECK_HTTPS_ONLY",
        _X,
        "Isolation gate check pod: `1` also proves the proxy refuses CONNECT on port 80, set in its pod spec",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_K8S_CHAT_PROXY_URL",
        _X,
        "Kubernetes runtime: the chat egress proxy `http://host:port` of the step chart's chat profile (chat CLI pods)",
    ),
    EnvVar("FABRIKANT_K8S_GATE_IMAGE", _X, "Kubernetes runtime: image with `python3` for the isolation gate"),
    EnvVar(
        "FABRIKANT_NETCHECK_PROXY",
        _X,
        "Egress proxy `host:port` for the isolation gate and the check pod, set in their pod spec",
        internal=True,
    ),
    EnvVar("FABRIKANT_K8S_STARTUP_TIMEOUT", _X, "Kubernetes runtime: seconds until an execution pod must run", "`300`"),
    EnvVar("FABRIKANT_K8S_MAX_SECONDS", _X, "Kubernetes runtime: upper bound of a pod's lifetime", "`21600`"),
    EnvVar(
        "FABRIKANT_K8S_INSTALLATION",
        _X,
        "Kubernetes runtime: label of this server's pods, unique among the servers sharing the namespace (required)",
    ),
    EnvVar(
        "FABRIKANT_EXECUTION_ENV_<NAME>",
        _X,
        "Kubernetes runtime: the execution environment in the client process, kept apart from its own settings",
        secret=True,
        internal=True,
    ),
    EnvVar("FABRIKANT_K8S_RUNTIME_CLASS", _X, "Kubernetes runtime: `runtimeClassName` of the pods", "none"),
    EnvVar(
        "FABRIKANT_K8S_API_REQUIRED",
        _X,
        "Kubernetes runtime: `true` = the server exits at start when the Kubernetes API is unreachable, "
        "`false` = it logs a warning and starts",
        "`true`",
    ),
    EnvVar(
        "FABRIKANT_K8S_POD_METRICS",
        _X,
        "Kubernetes runtime: sample step-pod CPU/memory from `pods.metrics.k8s.io` (needs the steps chart's "
        "`metrics.enabled=true` grant); off preserves the existing behaviour",
        "`false`",
    ),
    EnvVar("FABRIKANT_K8S_PULL_POLICY", _X, "Kubernetes runtime: image pull policy", "`IfNotPresent`"),
    EnvVar("FABRIKANT_K8S_RUN_JOB_IMAGE", _X, "Kubernetes run job: image of the orchestrator container"),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_SERVICE_ACCOUNT",
        _X,
        "Kubernetes run job: ServiceAccount of the orchestrator pod",
        "`default`",
    ),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_TTL_SECONDS",
        _X,
        "Kubernetes run job: `ttlSecondsAfterFinished` of finished Jobs",
        "`86400`",
    ),
    EnvVar("FABRIKANT_K8S_RUN_JOB_CPU_REQUEST", _X, "Kubernetes run job: CPU request", "`100m`"),
    EnvVar("FABRIKANT_K8S_RUN_JOB_MEMORY_REQUEST", _X, "Kubernetes run job: memory request", "`256Mi`"),
    EnvVar("FABRIKANT_K8S_RUN_JOB_CPU_LIMIT", _X, "Kubernetes run job: CPU limit", "`1`"),
    EnvVar("FABRIKANT_K8S_RUN_JOB_MEMORY_LIMIT", _X, "Kubernetes run job: memory limit", "`1Gi`"),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_IMAGE_PULL_SECRETS",
        _X,
        "Kubernetes run job: comma-separated Secret names for `imagePullSecrets` (references only)",
    ),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_SECRET_ENV",
        _X,
        "Kubernetes run job: JSON list of `{name, secret, key}` Secret environment references (never values)",
    ),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_SECRET_NAME",
        _X,
        "Kubernetes run job: Secret whose keys back `FABRIKANT_AGENT_ENV_EXTRA` in the orchestrator pod "
        "(forwarded as secret references)",
    ),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_NAMESPACE",
        _X,
        "Kubernetes run job: namespace the orchestrator Jobs are created in (empty: `FABRIKANT_K8S_NAMESPACE`)",
    ),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_ENV",
        _X,
        "Kubernetes run job: JSON list of `{name, value}` plain environment variables of the orchestrator pod",
    ),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_CA",
        _X,
        "Kubernetes run job: JSON `{secret, key}` Secret mounted into the orchestrator pod as the database "
        "CA certificate",
    ),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_VOLUME",
        _X,
        "Kubernetes run job: JSON `{claim, mountPath}` PersistentVolumeClaim mounted into the orchestrator pod",
    ),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_AFFINITY",
        _X,
        "Kubernetes run job: JSON label map of the server pod the orchestrator pod must share a node with "
        "(required pod affinity; empty: no affinity)",
    ),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUMES",
        _X,
        "Kubernetes run job: JSON list of extra Kubernetes volume specs of the orchestrator pod "
        "(references only, e.g. a Secret with a GitHub App key)",
    ),
    EnvVar(
        "FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUME_MOUNTS",
        _X,
        "Kubernetes run job: JSON list of extra volumeMount specs of the orchestrator container; each mount "
        "name must be one of FABRIKANT_K8S_RUN_JOB_EXTRA_VOLUMES or a reserved pod volume present in the run "
        "Job (data, db-ca)",
    ),
    EnvVar(
        "FABRIKANT_RUN_REQUEST",
        _X,
        "Serialized run request read by `fabrikant run-job` in the orchestrator container",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_SANDBOX_AGENT_ID",
        _X,
        "Marker of one sandbox run on the agent's processes, used to stop all of them",
        internal=True,
    ),
    EnvVar("FABRIKANT_SANDBOX_IMAGE", _X, "Image of the agent containers", "`fabrikant/agent-sandbox:latest`"),
    EnvVar(
        "FABRIKANT_SANDBOX_IMAGE_<NAME>",
        _X,
        "Reference for an image name of a spec's `sandbox.image` or a shell/agent step's `image` (step wins; "
        "`godot` → `FABRIKANT_SANDBOX_IMAGE_GODOT`); specs name "
        "images, the deployment maps names to references, ideally digest-pinned (ADR 0054 amendment 2026-12-09)",
    ),
    EnvVar("FABRIKANT_SANDBOX_MEMORY", _X, "Memory limit per container", "`4g`"),
    EnvVar("FABRIKANT_SANDBOX_CPUS", _X, "CPU limit per container", "`2`"),
    EnvVar("FABRIKANT_SANDBOX_PIDS_LIMIT", _X, "Process limit per container", "`512`"),
    EnvVar(
        "FABRIKANT_SANDBOX_WORK_SIZE", _X, "Size of the working clone's tmpfs, counted against the memory limit", "`2g`"
    ),
    EnvVar(
        "FABRIKANT_SANDBOX_TMP_SIZE",
        _X,
        "Size of the container's /tmp volume (test runners write temp files there; also holds the uv cache)",
        "`2g`",
    ),
    EnvVar("FABRIKANT_SANDBOX_USER", _X, "`uid:gid` inside the container", "the host user; `10001:10001` as root"),
    EnvVar("FABRIKANT_SANDBOX_NETWORK", _X, "Docker network of the agent containers", "`fabrikant-sandbox`"),
    EnvVar("FABRIKANT_SANDBOX_SUBNET", _X, "Subnet of the sandbox network", "`172.28.0.0/16`"),
    EnvVar("FABRIKANT_EGRESS_PORT", _X, "Host port of the egress proxy", "`8899`"),
    EnvVar("FABRIKANT_EGRESS_IMAGE", _X, "Image of the egress proxy", "tinyproxy, pinned by digest"),
    EnvVar("FABRIKANT_EGRESS_SUBNET", _X, "Subnet of the egress network", "`172.27.0.0/16`"),
    EnvVar(
        "FABRIKANT_EGRESS_MAX_CLIENTS",
        _X,
        "Maximum concurrent client connections of the egress proxy (tinyproxy MaxClients)",
        "`50`",
    ),
    EnvVar(
        "FABRIKANT_EGRESS_IDLE_TIMEOUT",
        _X,
        "Idle timeout in seconds per proxied connection of the egress proxies (tinyproxy Timeout, 1-86400)",
        "`600`",
    ),
    EnvVar(
        "FABRIKANT_EGRESS_HTTPS_ONLY",
        _X,
        "Truthy: the egress proxies render only `ConnectPort 443` (no CONNECT tunnel to port 80)",
        "off",
    ),
    EnvVar("FABRIKANT_EGRESS_PROXY_URL", _X, "Proxy URL as the agent containers see it", "the fabrikant egress proxy"),
    EnvVar("FABRIKANT_EGRESS_ALLOWLIST", _X, "Comma-separated domains allowed in addition to the built-in ones"),
    EnvVar("FABRIKANT_EGRESS_ALLOWLIST_FILE", _X, "File with further allowed domains"),
    EnvVar(
        "FABRIKANT_CHAT_SANDBOX_NETWORK",
        _X,
        "Docker network of the chat copilot's CLI containers",
        "`fabrikant-chat-sandbox`",
    ),
    EnvVar(
        "FABRIKANT_CHAT_MCP_TOKEN",
        _X,
        "Chat copilot: the MCP token of one chat request, inside its sandbox container only (memory)",
        secret=True,
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_CHAT_MCP_CA_PEM",
        _X,
        "Chat copilot: the content of `FABRIKANT_CHAT_MCP_CA`, inside the sandbox container only",
        internal=True,
    ),
    EnvVar("FABRIKANT_CHAT_SANDBOX_SUBNET", _X, "Subnet of the chat sandbox network", "`172.29.0.0/16`"),
    EnvVar(
        "FABRIKANT_CHAT_EGRESS_SUBNET",
        _X,
        "Subnet of the chat proxy's bridge; its first address is where the chat MCP listener binds (Docker)",
        "`172.30.0.0/16`",
    ),
    EnvVar("FABRIKANT_CHAT_EGRESS_PORT", _X, "Host port of the chat egress proxy", "`8898`"),
    EnvVar(
        "FABRIKANT_CHAT_EGRESS_PROXY_URL",
        _X,
        "Proxy URL as the chat containers see it",
        "the fabrikant chat egress proxy",
    ),
    EnvVar(
        "FABRIKANT_CHAT_EGRESS_ALLOWLIST",
        _X,
        "Comma-separated domains chat containers may reach besides the chat CLIs' API hosts and the MCP host",
    ),
    EnvVar("FABRIKANT_ENV_FILE", _H, "Env file with the GitHub tokens", "`~/.config/fabrikant/fabrikant.env`"),
    EnvVar(
        "FABRIKANT_COMMIT_VIA", _H, "How commits are pushed: `git` or `api` (the project's `commit_via` wins)", "`git`"
    ),
    EnvVar(
        "FABRIKANT_REVIEWER_LOGIN",
        _H,
        "Reviewer login for the escalation check; unset: asked from `gh`, which GitHub App tokens may not do",
    ),
    EnvVar(
        "FABRIKANT_GITLAB_HOST",
        _H,
        "GitLab host fallback (order: URL in the step's `repo`, `gitlab_host`, URL in `github`, this variable, `gitlab.com`)",
        "`gitlab.com`",
    ),
    EnvVar("FABRIKANT_GITLAB_TOKEN", _H, "GitLab token (fallback for every role)", secret=True),
    EnvVar(
        "FABRIKANT_GITLAB_BUILDER_TOKEN",
        _H,
        "GitLab project access token for the builder (`dev`) role",
        secret=True,
    ),
    EnvVar(
        "FABRIKANT_GITLAB_REVIEWER_TOKEN",
        _H,
        "GitLab project access token for the reviewer (`reviewer`) role",
        secret=True,
    ),
    EnvVar("FABRIKANT_GITLAB_TOKEN_FILE", _H, "File holding the GitLab token", "`~/.config/gitlab/token`"),
    EnvVar(
        "FABRIKANT_HOSTING",
        _H,
        "The spec's `hosting`, set for the shell steps of a run (`pr-status.py` chooses the same provider)",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_GITLAB_BASE_URL",
        _H,
        "The spec's `gitlab_base_url`, set for the shell steps of a run (`pr-status.py` chooses the same provider)",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_PROJECT_ENV_FILE",
        _H,
        "Marks the env file as project-specific for subprocesses of a run",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_GH_IDENTITY",
        _H,
        "The `github_identity` of a step (agent env or sandboxed shell), set by fabrikant: an isolated "
        "runtime keeps that identity's token fresh in the sandbox while the step runs (#573). A shell "
        "step's `env:` cannot set it (or `FABRIKANT_ENV_FILE`/`FABRIKANT_PROJECT_ENV_FILE`): validation "
        "rejects it and the sandbox env keeps fabrikant's derived value or its absence (#594)",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_GH_WRAPPER_ACTIVE",
        _H,
        "Recursion guard marker set by the sandbox `gh` wrapper before exec; a re-entered wrapper exits 127",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_PROTECTED_PATHS",
        _H,
        "The spec's `protected_paths` (JSON), set for the agents and shell steps of a run: "
        "`python -m fabrikant.push` enforces them (ADR proposal 0078)",
        internal=True,
    ),
    EnvVar(
        "FABRIKANT_NO_ENV_FILE",
        _G,
        "Set (to anything) to import fabrikant without `fabrikant.env`; used by the tests",
        internal=True,
    ),
)
