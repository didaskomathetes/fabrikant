# Documentation Index

**Start here:** [`roadmap.md`](roadmap.md) — the living plan: what fabrikant has
shipped (per ADR), what is in flight, and what is open.

Current documentation for the fabrikant framework. Architecture decisions are in
[`adr/`](adr/README.md). 
## Living

| Document | Role |
|---|---|
| [getting-started.md](getting-started.md) | First steps and the recommended opt-ins that are off by default. |
| [roadmap.md](roadmap.md) | The plan: P0→P3 phases with a status per item (shipped / in-flight / open / deferred / dropped) and the factory KPIs. |
| [architecture.md](architecture.md) | Overview: principles, building blocks, where each topic is documented. |
| [configuration.md](configuration.md) | Env variables, spec sources, `vars`, loop templates, GitHub identity/signed commits, deployment profile. |
| [helm-values.md](helm-values.md) | Values of the Helm charts (generated). |
| [spec-reference.md](spec-reference.md) | Generated field reference of the spec (from the JSON schema). |
| [templates.md](templates.md) | Template library — bundled loop templates, `use:`/`with:`, adding a template (ADR 0067). |
| [steps.md](steps.md) | All step types, `issue`/`review` details, `extra_context`, gates, approval, tiers, substitution. |
| [triggers.md](triggers.md) | Triggers, pause/disable, incident round trip, alerts (`notify`). |
| [runs.md](runs.md) | Run lifecycle, failure classes, verdict, retry, run store, session log. |
| [golden-evals.md](golden-evals.md) | Golden runs — pinned baseline + eval harness (`fabrikant golden` / `fabrikant eval`, ADR 0065/0068). |
| [chat.md](chat.md) | Chat commands, LLM providers, named connections. |
| [api.md](api.md) | HTTP API routes. |
| [flow-map.md](flow-map.md) | Flow map (ADR 0092): how issues and PRs travel between a project's loops, the flow view, memories on the map. |
| [memory.md](memory.md) | Project memory (ADR 0079): approved facts and decisions, `memory_change` requests, the memory view. |
| [mcp.md](mcp.md) | MCP server on stdio (ADR 0064): client config, opt-in tools, spec changes as decision requests. |
| [auth.md](auth.md) | Local users, roles, OIDC login. |
| [security.md](security.md) | Security controls summary (see also [threat-model.md](threat-model.md)). |
| [cli.md](cli.md) | CLI command reference. |
| [operations.md](operations.md) | systemd units, auto-update, worker pool, parallel runs and worktrees. |
| [development.md](development.md) | Dev setup, tests, lint gate. |
| [backends.md](backends.md) | Agent backends (`opencode`, `claude_code`, `codex`, `copilot`): interface, transports, models, permissions, auth, sandbox/egress layers. |
| [ci.md](ci.md) | GitHub CI workflow (`test`, `postgres`, `sandbox`, `kubernetes`, `gitlab`, `browser`, `package`, `classifier` jobs; `release.yml` for tags), secrets handling, artifact-leak rules. |
| [../deploy/helm/fabrikant/](../deploy/helm/fabrikant/README.md) | Helm chart: the server on Kubernetes (runs execute in the server pod unless the Kubernetes sandbox runtime is on). |
| [plugins.md](plugins.md) | Installing fabrikant (pip/Docker), `fabrikant init`, writing step plugins (ADR 0069). |
| [releasing.md](releasing.md) | Release process: tag-driven PyPI + GHCR publish (ADR 0069). |
| [relay.md](relay.md) | Relay tasks: spec config, how to write a brief, the session/audit flow, and how to intervene. |
| [sonarqube.md](sonarqube.md) | Local SonarQube setup, `sonar-scan.sh` usage (incl. PR mode), PR comments via fabrikant loops. |
| [threat-model.md](threat-model.md) | Threat model behind the security controls. |
| [screenshots/](screenshots/) | UI screenshots. |
