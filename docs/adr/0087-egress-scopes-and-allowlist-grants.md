# ADR 0087: Egress requirements, scopes, per-run credentials and approved allowlist additions (amends ADR 0051)

**Status:** Accepted (2026-12-15; planned for 0.4.x; the open questions below are still undecided, and the
proxy choice stands only if the reconfigure test of question 3 passes)
**Relates to:** issue #484; ADR 0051 (egress default-deny), ADR 0054 (sandbox), ADR 0075 (Kubernetes), ADR 0078
(decision requests); issues #142, #173, #431, #443, #477, #478, #483, #485, #494, #516
**Would amend (on acceptance):** ADR 0051
**Depends on:** the project id (#478) and the per-operation roles (ADR 0086, #483); credentials design (#477)
**Release:** 0.4.x, after its dependencies; not 0.4.0 (ADR 0085, open question 3). Roles are `admin` and `operator`
only (ADR 0086 decision 7); adding a host needs an admin (decision 4), the other operations are ADR 0086 question 1.

## Context

ADR 0051 puts agent containers behind a Tinyproxy with one allowlist value per installation: one filter file per
proxy, clients admitted by subnet, no notion of which project or run a request comes from. A project that needs one
extra host opens it for every project. Keying entries on the project name would not help: a spec controls its name,
so a renamed or re-created project could inherit entries. A spec has no `egress:` key today; #431 had proposed one,
which would let whoever writes a spec grant itself access. The filter is a file, which ADR 0078 and ADR 0075 do not
treat as durable state. **The metrics need it too:** Tinyproxy identifies a client only by its
subnet, so egress requests and bytes cannot be broken down by run or project (#284); the metrics PR (#540) reports
them per host only, and its egress part is reworked when the new proxy's log format and per-run credentials exist.

## Decision

1. **The proxy is chosen by requirements, not named by the architecture:** secure, actively maintained, fast,
   per-client rules, and rule reloads that do not drop connections. **Squid** is the current choice (per-user rules
   through proxy authentication, `squid -k reconfigure`, an external ACL helper for later run grants). It can be
   swapped if it falls short of a requirement.
2. **Two scopes: installation and project.** Project entries are keyed by the **immutable project id**, never by
   the name. A project's runs may reach the installation entries plus their project's active entries. There is no run
   scope in the allowlist.
3. **Per-run proxy credentials.** Each run authenticates to the proxy with its own credential, from which the proxy
   knows the project. The credential expires when the run ends and is redacted from logs.
4. **The allowlist is the only source of egress grants**, managed by the operator. A spec declares no egress. A
   decision request that an **admin** approves can add a host to a project's allowlist: the decision writes to the
   allowlist, it is not a second source.
5. **The allowlist lives in the database** and is rendered into the proxy configuration. This is required by approved
   additions, by keys on the project id, and by archiving: archiving a project deactivates its entries (kept, marked
   inactive), and unarchive offers to reactivate them after confirmation.
6. **Allowlist changes are their own decision-request kind**, `egress_change`, with the operations `add`, `remove`,
   `deactivate` and `reactivate` (roles and sources: #483). The subject names the operation, the scope, the
   project id and the host. Hosts are validated as today (a host name with at least two labels, no IP literals), at
   creation and when the configuration is rendered.
7. **Run-scoped grants are not part of this ADR** (#485). #431 is narrowed to project scope, as part of the #443
   work.

## Changes to ADR 0051

These take effect when this ADR is accepted. ADR 0051's text is not changed here.

- **Proxy:** the Tinyproxy bullet of "Decision" is replaced by decision 1, including its configuration and filter
  format. Hardening, pinning the image by digest and testing against the real proxy stay.
- **Allowlist:** the bullet and the amendment of 2026-12-10 (one value per installation from env, file or chart
  value) are replaced by decisions 2, 4 and 5. Fail-closed validation stays. The pre-flight check of an LLM
  connection's host keeps reading the same data the proxy is rendered from.
- **"Scoped, additive grants"** (amendment 2026-12-10, item 3): project scope is now decided here; run scope is #485.
- **Denied requests** stay an injection signal. The log parser is written for the new proxy's format, and a denial
  can name the run.
- **Unchanged:** default deny, the Docker network topology and the Kubernetes NetworkPolicies.

## Consequences

- One project's extra host no longer opens it for all projects, and an addition is reviewed and audited.
- Replacing the proxy touches `egress.py`, the chart, the denied-log parser and the refusal hints, and needs tests
  against the real proxy. The one-domain-per-line file and the chart allowlist values change their role
  (open question 1).
- The credential is in the step's environment, so the agent in that step can read it. Expiry limits it to the run; it
  grants no more than the run already has.
- Changing egress no longer needs `helm upgrade` or `fabrikant egress start`; something must render and reload the
  proxy when the database changes (open question 2).
- ADR 0051's residual risks remain: without the sandbox, a shared `opencode serve` process is not behind the proxy,
  allowed domains are channels, and concurrent containers share the sandbox network.
- Stages depend on other work: project scope needs the project id (#478), credentials need #477.

## Alternatives considered

- **Keep Tinyproxy:** one filter per instance and no per-client rules; one proxy per project would multiply
  containers, networks and reloads.
- **Envoy:** can do the same with dynamic configuration, but is heavier to run.
- **Spec-declared `egress:`:** a spec would grant itself access.
- **A run scope in the allowlist:** an entry cannot be written in advance for a run that does not exist yet.
- **Keys on the project name:** a spec controls the name.

## Open questions

Not decided. Each has a recommendation.

1. **What happens to the built-ins, `FABRIKANT_EGRESS_ALLOWLIST`, the allowlist file and the chart value
   `egressProxy.allowlist`?** Recommendation: built-ins stay in the package as installation entries; the others are
   imported once into the database and then ignored, with a `doctor` warning. A declarative source for installation
   entries belongs to the team model (#476).
2. **Who renders and reloads, in particular on Kubernetes**, where the server may only read the ConfigMap today?
   Recommendation: a small agent beside the proxy that pulls the rendered configuration from the server, so the
   server gets no write access to the cluster.
3. **Does Squid meet "reloads do not drop connections"?** Squid's own feature notes say reconfigure is a simulated
   shutdown with listening ports closed for a moment, among other effects
   (wiki page "Features/HotConf"). Recommendation: test reconfigure under load with open `CONNECT` tunnels before
   acceptance; if it fails, use an external ACL helper for changes, or choose another proxy.
4. **Credential design** (issue, transport, revocation, redaction) depends on #477. Recommendation: a random token
   per run, stored only as a hash, delivered through the memory-only transport of ADR 0075.
5. **Clients that are not runs** (host clients on the published port, the pre-flight check, chat containers).
   Recommendation: each gets its own installation-scoped credential; no unauthenticated access by subnet.
6. **The chat proxy and `chat.allowlist`** (ADR 0078 "Chat copilot"). Recommendation: unchanged and configured as
   today; moving it is a later step.
7. **A `*` entry** (all hosts, to "switch egress off" while traffic stays logged). Recommendation: not allowed.
8. **Roles of `remove`, `deactivate` and `reactivate`**: see the ADR for #483. Deactivation by an archive is part of the
   approved archive and needs no request of its own.
