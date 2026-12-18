<p align="center">
  <a href="../README.md"><img src="images/hero.svg" alt="fabrikant: the software factory" width="100%"></a>
</p>

# fabrikant documentation

Everything about writing, running and operating fabrikant loops. New here? Start with
**[getting started](getting-started.md)**, then read the [architecture overview](architecture.md).
The living plan, with what has shipped, what is in flight and what is open, is the **[roadmap](roadmap.md)**.
Architecture decisions are recorded in the [ADRs](adr/README.md).

## 🚀 Start here

| Page | What you'll find |
|---|---|
| [Getting started](getting-started.md) | First steps and the recommended opt-ins that are off by default. |
| [Architecture](architecture.md) | Principles, building blocks, components, and where each topic is documented. |
| [Roadmap](roadmap.md) | The plan: P0→P3 phases with a status per item (shipped / in-flight / open / deferred / dropped) and the factory KPIs. |

## ✍️ Write loops

| Page | What you'll find |
|---|---|
| [Configuration](configuration.md) | Env variables, spec sources, `vars`, loop templates, GitHub identity and signed commits, deployment profile. |
| [Spec reference](spec-reference.md) | Field reference of the spec, generated from the JSON schema. |
| [Step types](steps.md) | All step types, `issue`/`review` details, `extra_context`, gates, approval, tiers, substitution. |
| [Triggers and alerts](triggers.md) | Triggers, pause/disable, the incident round trip, alerts (`notify`). |
| [Templates](templates.md) | The template library: bundled loop templates, `use:`/`with:`, adding a template (ADR 0067). |

## 🤖 Agents

| Page | What you'll find |
|---|---|
| [Agent backends](backends.md) | `opencode`, `claude_code`, `codex`, `copilot`: interface, transports, models, permissions, auth, sandbox and egress layers. |
| [Relay tasks](relay.md) | Multi-session work: spec config, how to write a brief, the session/audit flow, and how to intervene. |
| [Project memory](memory.md) | Approved facts and decisions (ADR 0079), `memory_change` requests, the memory view. |
| [Golden evals](golden-evals.md) | Golden runs: a pinned baseline and the eval harness (`fabrikant golden` / `fabrikant eval`, ADR 0065/0068). |

## 🖥️ Use it

| Page | What you'll find |
|---|---|
| [Runs](runs.md) | Run lifecycle, failure classes, verdict, retry, run store, session log. |
| [CLI](cli.md) | Command reference. |
| [Chat](chat.md) | Chat commands, LLM providers, named connections. |
| [Flow map](flow-map.md) | How issues and PRs travel between a project's loops (ADR 0092), the flow view, memories on the map. |
| [HTTP API](api.md) | HTTP API routes. |
| [MCP server](mcp.md) | MCP server on stdio or, hosted, over streamable HTTP (ADR 0064): client config, API tokens, opt-in tools, spec changes as decision requests. |

## 🛡️ Secure it

| Page | What you'll find |
|---|---|
| [Security](security.md) | Summary of the security controls. |
| [Threat model](threat-model.md) | The threat model behind the security controls. |
| [Authentication](auth.md) | Local users, roles, OIDC login. |

## ⚙️ Operate it

| Page | What you'll find |
|---|---|
| [Operations](operations.md) | systemd units, auto-update, worker pool, parallel runs and worktrees. |
| [Metrics](metrics.md) | Prometheus metrics (`GET /api/metrics`). |
| [Helm chart](../deploy/helm/fabrikant/README.md) | The server on Kubernetes (runs execute in the server pod unless the Kubernetes sandbox runtime is on). |
| [Helm values](helm-values.md) | Values of the Helm charts (generated). |
| [SonarQube](sonarqube.md) | Local SonarQube setup, `sonar-scan.sh` usage (incl. PR mode), PR comments via fabrikant loops. |

## 🧑‍💻 Contribute

| Page | What you'll find |
|---|---|
| [Development](development.md) | Dev setup, tests, lint gate. |
| [Operator agent](operator-agent.md) | Playbook for driving fabrikant's own pipeline: feeding loops, watching runs, conflicts, merges, redeploys, handover (not worker context). |
| [Step plugins](plugins.md) | Installing fabrikant (pip/Docker), `fabrikant init`, writing step plugins (ADR 0069). |
| [CI](ci.md) | The GitHub CI workflow (`test`, `postgres`, `sandbox`, `kubernetes`, `gitlab`, `browser`, `package`, `classifier` jobs; `release.yml` for tags), secrets handling, artifact-leak rules. |
| [Releasing](releasing.md) | Release process: tag-driven PyPI + GHCR publish (ADR 0069). |
| [ADRs](adr/README.md) | Architecture decision records and their status. |
| [Screenshots](screenshots/) | UI screenshots. |
