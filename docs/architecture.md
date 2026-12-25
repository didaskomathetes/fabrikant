<sub>📚 [Docs](README.md) › [Start here](README.md#-start-here)</sub>

# Architecture overview

fabrikant defines agentic development loops as YAML specs, runs them locally and lets you steer them from a web
UI or a chat. One engine process (`fabrikant serve`) watches triggers and executes loops; the UI at
`http://127.0.0.1:8321` shows projects, loops, runs, live logs and a chat interface. Decisions live in
the [ADRs](adr/README.md); the plan is in the [roadmap](roadmap.md).

## Principles

- Local (127.0.0.1), no cloud backend, no frontend build step.
- **Python 3.11+** (`requires-python` in `pyproject.toml`). Runtime dependencies: PyYAML, ruamel.yaml, jsonschema,
  SQLAlchemy + Alembic (run store), cryptography (connection secrets), mcp (MCP server). The UI is vanilla
  JS. One Python package (`src/fabrikant/`).
- The conductor is deterministic code, not an LLM; agents are replaceable workers ([backends](backends.md)).
- Git projects run in **isolated worktrees**; the main checkout is never touched ([operations](operations.md#parallel-runs-and-worktrees-adr-0028)).
- **Never push to protected branches** (`main`/`master`, the default branch, `protected_branches`); a run pushes to
  its one bound branch, results go out as a branch + PR.
- One project = one spec; one loop = ordered steps; one run = a record in the run store + a log ([runs](runs.md)).
- **Autonomy with gates:** loops run on their own; only steps marked `approval: true` (or tier 2+ loops) pause
  the run until a human approves ([steps](steps.md#gates-approval-and-tiers)).

## Building blocks

| Concept | Where to read |
|---|---|
| Spec format, sources, `vars`, loop templates | [configuration.md](configuration.md), [spec-reference.md](spec-reference.md) |
| Step types (`shell`, `git`, `pr`, `agent`, `llm`, `review`, `issue`, ...) | [steps.md](steps.md) |
| Triggers (cron, `on_issue`, `on_pr`, webhook, alert, Slack), pause/disable, alerts | [triggers.md](triggers.md) |
| Agent backends and sandboxing | [backends.md](backends.md) |
| Runs, failure classes, retry, run store, session log | [runs.md](runs.md) |
| Relay tasks (multi-session work) | [relay.md](relay.md) |
| Chat, LLM providers, connections | [chat.md](chat.md) |
| HTTP API | [api.md](api.md) |
| Authentication, roles, OIDC | [auth.md](auth.md) |
| Security controls and threat model | [security.md](security.md), [threat-model.md](threat-model.md) |

## Components

Each substrate-specific piece sits behind a port, so deployments (local, server, cluster) differ only in which
adapter is registered. The diagram (the README shows a drawn version of it, `docs/images/architecture.svg`, generated
by `scripts/render-readme-art.py`: keep the two in step):

```mermaid
flowchart LR
    subgraph In["Inputs"]
        TR["Triggers<br/>cron · issue/PR · webhook · Slack"]
        UI["Web UI · CLI · Chat · MCP"]
    end
    SP[("Specs<br/>YAML + plugins")]
    subgraph Core["Engine"]
        SCH["Scheduler"]
        ENG["Conductor<br/>deterministic, gates"]
        LCH["Run launcher<br/>port"]
    end
    subgraph Work["Execution"]
        RUN["Runner<br/>steps · worktree"]
        AG["Agent backend<br/>Claude · Codex · Copilot · opencode"]
        SBX["Sandbox<br/>per-run container"]
    end
    EGR["Egress proxy<br/>default-deny allowlist"]
    GW["Tool gateway<br/>memory · fetch · preview"]
    ST[("Run store<br/>+ session logs")]
    HOST["Code host<br/>GitHub · GitLab"]
    NET(("Internet<br/>LLM APIs"))

    TR --> SCH --> ENG
    UI <--> ENG
    SP --> ENG
    ENG --> LCH --> RUN
    RUN --> AG
    AG --- SBX
    SBX --> EGR --> NET
    SBX -.-> GW -. via server .-> ST
    RUN --> HOST
    ENG <--> ST
    RUN --> ST
    ENG -. approval gate .-> UI
```

The components map to code as follows:

| Component | Role | Code |
|---|---|---|
| Scheduler | cron, file, issue/PR and Slack triggers | `scheduler.py`, `webhook.py` |
| Conductor | deterministic loop engine, approval gates, retries | `engine.py`, `approval.py` |
| Run launcher (port) | executes run work; `inprocess` worker pool or `k8s-job` Kubernetes Job, ECS later | `launcher/`, `k8s/job_launcher.py` |
| Runner | steps in an isolated git worktree | `steps/`, `gitops.py` |
| Agent backend (port) | replaceable CLI/server agents | `backends/` |
| Sandbox | optional per-run agent container (`FABRIKANT_SANDBOX=1`), ADR 0054 exchange | `sandbox.py` |
| Sandbox runtime port | where an execution runs: host, Docker or Kubernetes (`FABRIKANT_SANDBOX_RUNTIME`, ADR 0075); the core imports no adapter | `execution/`, `k8s/` |
| Egress proxy | default-deny allowlist for agent traffic (ADR 0051) | `egress.py` |
| Tool gateway (preview) | MCP tools for sandboxed agents in the egress network, forwarding to the server: memory reads now (ADR 0095), the fetcher and further providers later (#724); the sandbox holds only an opaque session id, the run token stays with the gateway | `memory/gateway_service.py`, `memory/gateway.py`, `fetch/` |
| Run store | SQL store (SQLite or PostgreSQL), session log | `runs/store.py`, `runs/store_sql.py` |
| Code host (port) | GitHub, GitLab or registered provider | `hosting/` |

## Usage in practice

fabrikant runs several private projects in production, for example a CMS migration (issue-to-PR loop with
approval gate and failure alerts), a game project (lint/test loops) and a meeting pipeline. Their specs stay
with each project (`FABRIKANT_DATA` or `.fabrikant/fabrikant.yaml` in the repo).
