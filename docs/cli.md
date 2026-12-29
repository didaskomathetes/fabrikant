<sub>📚 [Docs](README.md) › [Use it](README.md#-use-it)</sub>

# CLI reference

`fabrikant` is the console script from `pyproject.toml`. From a source checkout use `uv run fabrikant ...` or
`python -m fabrikant ...`. The tables below are generated from the argument parser
(`uv run python scripts/docgen.py`); `fabrikant <command> --help` shows the same. Deployment profiles:
[configuration](configuration.md#deployment-profile-adr-0056).

<!-- [[[cog gen.cli_commands() ]]] -->

Global options, written before the command: `--profile <homelab|cloud>` (Deployment profile; default: $FABRIKANT_PROFILE, otherwise homelab).

| Command | Purpose |
|---|---|
| `init [<dir>]` | Scaffold a project directory (specs, fabrikant.env, plugin skeleton) |
| `list [--json]` | Show projects + loops |
| `validate [<specs>...] [--offline]` | Validate specs |
| `project add <path> [--paused]` | Register the fabrikant spec of a target repository |
| `project remove <path>` | Deregister the target repository's spec (removes no files or data) |
| `template list` | List all templates (bundled + user dir) with required parameters |
| `template create <name> [--project <PROJECT>] [--out <OUT>] [--force]` | Scaffold a new spec from a template |
| `run <project> <loop> [--note <NOTE>] [--var <K=V>]` | Run a loop |
| `run-job` | Run one serialized run request from FABRIKANT_RUN_REQUEST (orchestrator container) |
| `dispatch` | Claim queued runs from the run store and start them (dispatcher; no HTTP) |
| `replay <run_id> [--project <PROJECT>] [--yes] [--allow-unknown-environment]` | Re-execute a finished run with pinned inputs (ADR 0061) |
| `golden capture <project> <loop> <run_id> [--name <NAME>] [--force]` | Pin a golden from a finished run |
| `golden show <project> [<name>]` | Show goldens |
| `eval [<project>] [<loop>] [--name <NAME>] [--golden <RUN_ID>] [--yes] [--allow-unknown-environment]` | Compare a loop against its golden baseline |
| `runs [--project <PROJECT>] [--limit <LIMIT>]` | Run history, a single run, or its export |
| `runs show <run_id> [--project <PROJECT>]` | Show a single run (fields, steps, session log) |
| `runs export <run_id> [--project <PROJECT>]` | Export a single run + session log as JSON |
| `serve [--port <PORT>] [--host <HOST>]` | Start engine + UI |
| `mcp [--read-only] [--allow-approvals] [--allow-spec-write]` | MCP server (stdio): runs, specs, approvals for MCP-capable agents |
| `memory-gateway serve` | Start the memory gateway service (configured by environment variables) |
| `requests list\|show\|approve\|reject\|answer [<id>] [--note <NOTE>] [--yes] [--response <RESPONSE>] [--status <STATUS>] [--project <PROJECT>] [--kind <KIND>]` | decision requests (ADR proposal 0078): list \| show <id> (prints the diff) \| approve <id> [--note] \| reject <id> --note (gives up a human_input question) \| answer <id> --response TEXT [--note] (human_input) |
| `memory list\|show [<id>] [--status <STATUS>] [--project <PROJECT>] [--kind <KIND>]` | project memory (ADR 0079): list [--project --status --kind] \| show <id> (every version). Memories are proposed as memory_change requests and decided with `fabrikant requests` |
| `approve <run_id> [--project <PROJECT>] [--note <NOTE>] [--yes] [--wait] [--timeout <SECONDS>]` | Approve the gate of a needs_approval run (records the decision; the server resumes it) |
| `reject <run_id> [--project <PROJECT>] [--note <NOTE>] [--wait] [--timeout <SECONDS>]` | Reject the gate of a needs_approval run with --note (ends it) |
| `cancel <run_id> [--project <PROJECT>] [--note <NOTE>]` | Record a cancel request for a run (the running server acts on it) |
| `migrate-runs [--dry-run] [--db-url <DB_URL>] [--sessionlog <PATH>]` | Move run JSON files and the session log into the SQL run store (idempotent, ADR 0034) |
| `retry-backfill` | Create retry chains for triggers whose runs all failed (one-off, idempotent, ADR 0036) |
| `pause <project> [<loop>] [--until <ISO>]` | Pause triggers (manual runs stay allowed) |
| `resume <project> [<loop>]` | Resume project/loop |
| `disable <project> [<loop>] [--until <ISO>]` | Block triggers AND manual runs |
| `user add\|passwd\|role <name> [viewer\|operator\|admin] [--password-stdin]` | Manage users (FABRIKANT_AUTH=local, ADR 0030) |
| `token create <user> [--name <NAME>] [--expires-days <DAYS>]` | Create a token for a user; prints its secret once |
| `token list [<user>]` | List tokens (never their secrets) |
| `token revoke <id>` | Revoke a token; a client using it is refused from its next call |
| `chat <message>...` | Send a chat command or question to the copilot |
| `alert [<test>] [--project <PROJECT>]` | Send a test message to the alert channels |
| `agent-env` | Print the scrubbed agent env as KEY=VALUE (ADR 0050, for opencode-serve) |
| `egress start\|stop\|status` | Default-deny egress proxy (ADR 0051) |
| `fetch <url> [--approved-domains <APPROVED_DOMAINS>] [--approved-urls <APPROVED_URLS>] [--out <OUT>] [--ledger <LEDGER>] [--spec <SPEC>] [--loop <LOOP>] [--detectors <DETECTORS>] [--json]` | Research fetcher: fetch a page, clean it, injection scan (ADR 0060) |

### Arguments and options

| Command | Argument | Meaning |
|---|---|---|
| `init` | `<dir>` | Target directory (default: current directory) |
| `list` | `--json` | Result as JSON (incl. run state) |
| `validate` | `<specs>...` | Only these spec files (default: all sources) |
| `validate` | `--offline` | Skip checks that depend on this machine, such as the root directory (for CI) |
| `project add` | `<path>` | Repo root containing .fabrikant/fabrikant.yaml |
| `project add` | `--paused` | Register the project paused (no triggers fire until resumed) |
| `project remove` | `<path>` | Repo root containing .fabrikant/fabrikant.yaml |
| `template create` | `<name>` | Template name (e.g. develop, docs, hotfix, dogfood) |
| `template create` | `--project <PROJECT>` | Project name for the scaffolded spec (default: template name) |
| `template create` | `--out <OUT>` | Output directory (default: the primary projects dir) |
| `template create` | `--force` | Overwrite an existing spec file |
| `run` | `--var <K=V>` | Initial variable (may be repeated; spec variables cannot be overridden) |
| `replay` | `--project <PROJECT>` | Project (otherwise derived from the run) |
| `replay` | `--yes` | Skip confirmation (required without a TTY) |
| `replay` | `--allow-unknown-environment` | Run even if the baseline's sandbox configuration is unknown (prints a warning; comparison is not environment-checked) |
| `golden capture` | `<run_id>` | Id of the finished baseline run |
| `golden capture` | `--name <NAME>` | Golden name (default: loop name) |
| `golden capture` | `--force` | Capture even if the run is already the baseline of another golden (its mark is replaced) |
| `golden show` | `<name>` | A specific golden (default: all) |
| `eval` | `<project>` | Project (omit with --golden) |
| `eval` | `<loop>` | Loop (omit with --golden) |
| `eval` | `--name <NAME>` | Golden name (default: loop name) |
| `eval` | `--golden <RUN_ID>` | Resolve the golden from this run's run-store mark (ADR 0068) |
| `eval` | `--yes` | Skip the confirmation prompt (required without a TTY) |
| `eval` | `--allow-unknown-environment` | Run even if the baseline's sandbox configuration is unknown (prints a warning; comparison is not environment-checked) |
| `serve` | `--port <PORT>` | Port (default 8321 / FABRIKANT_PORT) |
| `serve` | `--host <HOST>` | Bind address (default 127.0.0.1 / FABRIKANT_HOST; otherwise FABRIKANT_AUTH=local) |
| `mcp` | `--read-only` | Hide and block start_run and the spec-write tools |
| `mcp` | `--allow-approvals` | No effect any more (agents never decide run gates, ADR 0078); accepted for old launch configurations |
| `mcp` | `--allow-spec-write` | Let the client ask for spec changes: create_decision_request with kind spec_change (opt-in; a human decides in the approvals inbox) |
| `requests` | `--note <NOTE>` | the decision's note (required to reject; it reaches the waiting run) |
| `requests` | `--yes` | Skip the confirmation prompt for irreversible approvals |
| `requests` | `--response <RESPONSE>` | answer: the answer to a human_input request (one of its choices or a text); an escalation's answer is quoted as a comment on its PR or issue (public on a public repository), the --note stays internal |
| `requests` | `--status <STATUS>` | list: comma-separated statuses (open, approved, rejected, applied, failed, stale, withdrawn, all) |
| `memory` | `--status <STATUS>` | list: active (default), expired or all |
| `approve` | `--note <NOTE>` | Optional note to the approval (reaches the resumed run) |
| `approve` | `--yes` | Skip the confirmation prompt for irreversible approvals |
| `approve` | `--wait` | Follow the run until it finishes (the server executes it) |
| `approve` | `--timeout <SECONDS>` | Maximum seconds to wait with --wait (default: no limit) |
| `reject` | `--note <NOTE>` | Why the run is rejected (required; reaches the next attempt) |
| `reject` | `--wait` | Follow the run until it finishes (the server executes it) |
| `reject` | `--timeout <SECONDS>` | Maximum seconds to wait with --wait (default: no limit) |
| `cancel` | `--note <NOTE>` | Optional note for the audit (persisted with the cancel request) |
| `migrate-runs` | `--dry-run` | Dry run: write nothing, list discrepancies |
| `migrate-runs` | `--db-url <DB_URL>` | Target (default: FABRIKANT_DB_URL or state/fabrikant.db) |
| `migrate-runs` | `--sessionlog <PATH>` | Legacy session log file to import (default: $FABRIKANT_HOME/sessionlog.db) |
| `pause` | `--until <ISO>` | Auto-resume time (ISO 8601, otherwise UTC) |
| `disable` | `--until <ISO>` | Auto-resume time (ISO 8601, otherwise UTC) |
| `user` | `viewer\|operator\|admin` | Role of the user (add: default viewer) |
| `user` | `--password-stdin` | Read the password from stdin (automation) |
| `token create` | `--name <NAME>` | Label, e.g. the client or machine it is for |
| `token create` | `--expires-days <DAYS>` | Expire after this many days (default: never) |
| `token list` | `<user>` | Only this user's tokens (default: every user's) |
| `fetch` | `<url>` | URL to fetch (requires auto-approval) |
| `fetch` | `--approved-domains <APPROVED_DOMAINS>` | Comma-separated domains (auto-approval) |
| `fetch` | `--approved-urls <APPROVED_URLS>` | Comma-separated exact URLs (auto-approval) |
| `fetch` | `--out <OUT>` | Output dir (sources/ + quarantine/) |
| `fetch` | `--ledger <LEDGER>` | Provenance ledger (JSONL) |
| `fetch` | `--spec <SPEC>` | Project spec (YAML) with access profiles |
| `fetch` | `--loop <LOOP>` | Loop/run name for profile resolution (default: relay) |
| `fetch` | `--detectors <DETECTORS>` | Comma-separated injection detectors: regex (default), llm-guard (extra injection-llm-guard); otherwise FABRIKANT_FETCH_DETECTORS |
| `fetch` | `--json` | Result as JSON |

<!-- [[[end]]] -->

`project add` and run worktree preparation add root-anchored `/.fabrikant-session/` and
`/.fabrikant-harness/` entries to the target repository's common local exclude (`info/exclude`), preserving
existing entries and never touching tracked files. Registration of a non-git directory still succeeds.

## Notes

- `serve` listens on `127.0.0.1:8321` by default. `fabrikant-mcp` is the same server as `mcp` ([MCP](mcp.md)).
- `approve` resumes and `reject` aborts a `needs_approval` run.
- `pause`, `disable`, `resume`: [pause/disable](triggers.md#pause--disable-adr-0019). `user`: local users ([auth](auth.md)).
- `golden`/`eval`: golden-run baselines and regression check ([golden evals](golden-evals.md), ADR 0065/0068).
  `golden capture` marks the run in the run store; `--force` re-marks a run that carries another golden.
- `requests` lists, shows and decides decision requests, `spec_change` and `memory_change` included (ADR 0078).
  A pending merge gate's detail (CLI `requests show` and the inbox) re-reads the PR head and required checks and marks
  any difference from the stored snapshot (display only: the snapshot, status and waiting run stay unchanged).
- `memory` lists and shows project memories (ADR 0079, [memory](memory.md)). `chat`: [chat](chat.md).
  `template`: [templates](templates.md). `replay`: deterministic re-execution (ADR 0061).
- `fetch` is the research fetcher (ADR 0060), `agent-env` prints the scrubbed env for a shared `opencode serve`
  ([backends](backends.md#security-layers-for-agent-processes)), `egress` manages the proxy of the agent containers
  (ADR 0051). `migrate-runs` and `retry-backfill` are one-off data migrations ([runs](runs.md)).

Exit codes of `golden`/`eval`: 0 ok / no regression, 1 regression, 2 error or inconclusive.
