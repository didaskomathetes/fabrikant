"""fabrikant — the software factory.

Dev loops as declarative code: specs (YAML) → engine (steps) → runs (JSON).
P0: local, file-based, stateless per run. P1: agent backends + SQLite.
P2: Postgres + queue + stateless workers. P3: ECS/GKE.

Module layout:
  config    paths, constants, env loading, time, locks
  secrets   secret masking (env + env files + spec env)
  context   output cap, variable substitution, risk-tier policy
  specs     spec loading & validation
  branches  branch overrides (in the store, ADR 0004)
  gitops    git worktrees, GitHub API, HTTP POST
  runs      run records (via the run store) and run logs (via the run log port, ADR 0083)
  runsearch run history: filters, full-text, cursor pagination (issue #163, ADR 0034)
  backends/ agent backends (opencode)
  sandbox   ADR 0054 exchange (bundle in, checked result back) + Docker rendering
  execution/ sandbox runtime port + registry (where isolated executions run: docker, …)
  steps/    step implementations (shell, git, pr, agent, http, llm, notify)
  engine    run_loop, step dispatch (re-exports the four slices below)
  engine_intent / engine_checkpoint / engine_worker / engine_gates
            intent formatting / checkpoint glue / worker pool + run starting / gates + decisions
  scheduler cron + on_file + on_issue + on_pr
  chat      chat commands + LLM copilot
  server    HTTP API + UI
  cli       command line
"""

from . import config, llm  # noqa: F401
from .backends import OpenCodeBackend
from .chat import _chat, _chat_alert_test, _chat_resume, _chat_start_run
from .config import new_run_id, now_id, utcnow
from .engine import RunRefusedError, _get_run_pool, _safe_run, _WorkerPool, run_loop
from .launcher import InProcessLauncher, RunLauncher, create_launcher
from .observability import redact_run_record
from .runs import claim_run, get_run, get_run_log, list_runs, runs_dir_for
from .scheduler import Scheduler, cron_matches
from .secrets import _redact
from .server import FabrikantHandler, serve
from .specs import _validate_spec, load_projects, load_spec, spec_path
from .steps import _SCHEMA_TYPES, _notify, _validate_schema

__all__ = [
    "OpenCodeBackend",
    "Scheduler",
    "FabrikantHandler",
    "config",
    "claim_run",
    "cron_matches",
    "create_launcher",
    "get_run",
    "get_run_log",
    "list_runs",
    "llm",
    "load_projects",
    "load_spec",
    "InProcessLauncher",
    "new_run_id",
    "now_id",
    "run_loop",
    "RunRefusedError",
    "runs_dir_for",
    "RunLauncher",
    "serve",
    "spec_path",
    "utcnow",
    "_SCHEMA_TYPES",
    "_get_run_pool",
    "_notify",
    "_redact",
    "redact_run_record",
    "_safe_run",
    "_validate_schema",
    "_validate_spec",
    "_WorkerPool",
    "_chat",
    "_chat_alert_test",
    "_chat_resume",
    "_chat_start_run",
]
