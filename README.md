<p align="center">
  <img src="docs/images/hero.svg" alt="fabrikant: an issue travels the develop loop: agent, lint and test, cross-model review, human gate, merged pull request" width="100%">
</p>

<p align="center">
  <a href="https://pypi.org/project/fabrikant/"><img src="https://img.shields.io/pypi/v/fabrikant?color=ffb454&labelColor=15181d&label=pypi" alt="PyPI version"></a>
  <a href="https://pypi.org/project/fabrikant/"><img src="https://img.shields.io/pypi/pyversions/fabrikant?color=56b6c2&labelColor=15181d" alt="Python versions"></a>
  <a href="https://github.com/didaskomathetes/fabrikant/actions/workflows/fabrikant-ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/didaskomathetes/fabrikant/fabrikant-ci.yml?branch=main&labelColor=15181d&label=ci" alt="CI status"></a>
  <a href="https://github.com/didaskomathetes/fabrikant/pkgs/container/fabrikant"><img src="https://img.shields.io/badge/ghcr.io-fabrikant-7ec699?labelColor=15181d&logo=docker&logoColor=white" alt="Container image"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-d8dee7?labelColor=15181d" alt="License: Apache 2.0"></a>
</p>

<p align="center">
  <a href="https://github.com/didaskomathetes/fabrikant#quick-start"><b>Quick start</b></a> ·
  <a href="docs/README.md"><b>Documentation</b></a> ·
  <a href="src/fabrikant/templates/README.md"><b>Templates</b></a> ·
  <a href="docs/architecture.md"><b>Architecture</b></a> ·
  <a href="docs/roadmap.md"><b>Roadmap</b></a>
</p>

---

**fabrikant** is a software factory you run yourself. You describe agentic development loops as YAML specs
(*pick up an issue, let an agent write the change, lint and test it, have a second model review it, merge it*) and
fabrikant runs them: on a schedule, on a new issue or PR, on a webhook, or when you press a button.

The conductor is deterministic code, not an LLM. Agents are replaceable workers. Every run happens in an isolated
git worktree, results leave as a branch + pull request (never a push to `main`), and only the steps you mark as
critical wait for a human. **Autonomy with gates.**

<p align="center">
  <img src="docs/images/demo.svg" alt="Terminal: pip install fabrikant, fabrikant init, fabrikant validate, fabrikant run hello greet, fabrikant serve" width="100%">
</p>

## Highlights

<table>
  <tr>
    <td width="33%" valign="top">
      <h3>📜 Loops as code</h3>
      Specs are YAML, checked against a JSON schema by <code>fabrikant validate</code>. Start from a bundled
      template with <code>use:</code> / <code>with:</code> and grow it step by step.
    </td>
    <td width="33%" valign="top">
      <h3>🚦 Autonomy with gates</h3>
      Loops run on their own. Steps marked <code>approval: true</code> and tier&nbsp;2+ loops pause until a human
      approves, in the web UI or with <code>fabrikant approve</code>.
    </td>
    <td width="33%" valign="top">
      <h3>🤖 Bring your own agent</h3>
      <code>claude_code</code>, <code>codex</code>, <code>copilot</code> and <code>opencode</code> backends, any
      model. Build with one model and review with another.
    </td>
  </tr>
  <tr>
    <td valign="top">
      <h3>🛡️ Safe by default</h3>
      Isolated worktrees, no pushes to protected branches, an optional per-run sandbox container behind a
      default-deny egress proxy. See the <a href="docs/threat-model.md">threat model</a>.
    </td>
    <td valign="top">
      <h3>⚡ Triggers everywhere</h3>
      Cron, new issues and PRs, file changes, webhooks, Slack and alerts, plus pause, disable and an incident
      round trip when something breaks.
    </td>
    <td valign="top">
      <h3>🧭 Steer from anywhere</h3>
      A web UI with live logs, a chat with LLM providers, a CLI, an HTTP API and an
      <a href="docs/mcp.md">MCP server</a> for your coding assistant.
    </td>
  </tr>
  <tr>
    <td valign="top">
      <h3>🔍 Runs you can audit</h3>
      Every run has a record, a session log, a failure class and a verdict. A dashboard tracks success rate,
      approvals, cost and cycle time. <a href="docs/golden-evals.md">Golden evals</a> catch regressions.
    </td>
    <td valign="top">
      <h3>🧩 Extensible</h3>
      Custom steps are plain Python packages registered through the <code>fabrikant.steps</code> entry point,
      with a plugin API in <code>fabrikant.sdk</code> that CI checks for breaking changes.
    </td>
    <td valign="top">
      <h3>🏗️ Runs where you do</h3>
      Laptop, systemd server, Docker or Kubernetes (Helm). Works with GitHub and
      <a href="docs/configuration.md#gitlab">GitLab</a>.
    </td>
  </tr>
</table>

## Quick start

Install it (Python 3.11+):

```bash
pip install fabrikant            # or: uv tool install fabrikant
# or run the container:
docker run -p 8321:8321 -v fabrikant-data:/data ghcr.io/didaskomathetes/fabrikant
```

Create a factory and run your first loop:

```bash
mkdir my-factory && cd my-factory
fabrikant init                   # projects/hello.fabrikant.yaml, fabrikant.env, plugins/ skeleton
fabrikant validate               # check the specs
fabrikant run hello greet        # run the hello loop once
fabrikant serve                  # engine + scheduler + web UI on http://127.0.0.1:8321
```

> [!IMPORTANT]
> Some recommended protections are **off by default** to keep the first setup simple: the agent sandbox, an
> approval before every merge, API authentication, and passing PR review threads to agents. Read
> [recommended opt-ins](docs/getting-started.md#recommended-opt-ins) before you point fabrikant at a real
> repository.

Next: [getting started](docs/getting-started.md) · [all CLI commands](docs/cli.md) ·
[Kubernetes with Helm](deploy/helm/fabrikant/README.md)

## What you can build

A spec is a few lines of YAML. This is the `hello` loop that `fabrikant init` writes:

```yaml
name: hello
root: .
loops:
  greet:
    tier: 1
    steps:
      - {type: shell, name: say-hello, cmd: "echo hello from fabrikant"}
```

And this is a full issue-to-merge pipeline. An issue labeled `ready for development` becomes a branch, an agent
writes the change, lint and tests run, a second model reviews the PR and asks for fixes, and the PR is merged.
A human decides only when the gate finds a change critical:

```yaml
name: webshop
root: ~/repos/webshop
loops:
  develop:
    use: develop                     # a bundled template
    with:
      repo: acme/webshop
      prompt_file: prompts/develop.prompt.md
      lint_cmd: ruff check .
      test_cmd: pytest -q
      builder_model: llama/my-model      # writes the change
      reviewer_model: llama/other-model  # reviews it: a different model
```

Bundled templates, ready to `use:`. Run `fabrikant template list` to see them all:

| Template | What it does |
|---|---|
| `develop` | issue → PR → cross-model review → merge; a human only for critical changes |
| `review-pr` | cross-model review of labeled pull requests |
| `bugfix-hitm` | failing test → root cause → fix → review → PR, with engineer gates at test, root cause and push |
| `hotfix` | the fast path onto a release branch, always through a human gate |
| `docs` | documentation issues → PR |
| `dogfood` | the minimal on-ramp: issue → agent → test → PR |
| `escalation` | turns `needs human` items into a waiting gate run |

Details and parameters: [template library](src/fabrikant/templates/README.md).

## The web UI

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/ui-project.png" alt="Project view: loops with their last run, cron triggers, run buttons and the run list"></td>
    <td width="50%"><img src="docs/screenshots/ui-dashboard.png" alt="Dashboard: runs, success rate, shipped commits, approval rate, cost and cycle time"></td>
  </tr>
  <tr>
    <td align="center"><sub>Projects, loops and runs, with pause, disable and run controls</sub></td>
    <td align="center"><sub>The dashboard: success rate, approvals, cost and cycle time</sub></td>
  </tr>
</table>

The UI also has approvals, a project memory, a flow map of how issues and PRs travel between loops, a schedule
and a chat. It needs no frontend build step: it is plain JavaScript served by the engine.

## How it fits together

Every box is a replaceable component behind a port, so the same engine runs on a laptop, a server or (with a
different run launcher) a cluster.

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
    RUN --> HOST
    ENG <--> ST
    RUN --> ST
    ENG -. approval gate .-> UI
```

With the sandbox on, agents never reach the internet directly: all egress goes through the allowlist proxy, and
results leave as a branch + PR on the code host. Component details: [architecture](docs/architecture.md).

## Documentation

| | |
|---|---|
| 🚀 **Start** | [Getting started](docs/getting-started.md) · [Architecture](docs/architecture.md) · [Roadmap](docs/roadmap.md) |
| ✍️ **Write loops** | [Spec reference](docs/spec-reference.md) · [Step types](docs/steps.md) · [Triggers and alerts](docs/triggers.md) · [Templates](docs/templates.md) · [Configuration](docs/configuration.md) |
| 🤖 **Agents** | [Agent backends](docs/backends.md) · [Relay tasks](docs/relay.md) · [Project memory](docs/memory.md) · [Golden evals](docs/golden-evals.md) |
| 🖥️ **Use it** | [Runs](docs/runs.md) · [CLI](docs/cli.md) · [Chat and LLM providers](docs/chat.md) · [Flow map](docs/flow-map.md) · [HTTP API](docs/api.md) · [MCP server](docs/mcp.md) |
| 🛡️ **Secure it** | [Security](docs/security.md) · [Threat model](docs/threat-model.md) · [Authentication](docs/auth.md) |
| ⚙️ **Operate it** | [Operations](docs/operations.md) · [Metrics](docs/metrics.md) · [Helm values](docs/helm-values.md) · [CI](docs/ci.md) |
| 🧑‍💻 **Contribute** | [Development](docs/development.md) · [Step plugins](docs/plugins.md) · [Releasing](docs/releasing.md) · [Decisions (ADRs)](docs/adr/README.md) |

The full index is in [docs/README.md](docs/README.md).

## Contributing

Contributions are welcome. Start with [CONTRIBUTING.md](CONTRIBUTING.md) and the [development guide](docs/development.md).
Significant design decisions are recorded as [ADRs](docs/adr/README.md), so open an issue before a large change.
Please follow the [Code of Conduct](CODE_OF_CONDUCT.md), and report security issues as described in
[SECURITY.md](SECURITY.md), not in public issues.

## License

fabrikant is licensed under the [Apache License 2.0](LICENSE).
