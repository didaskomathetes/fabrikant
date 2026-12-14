# ADR 0051: Egress default-deny — agent internet access only through the allowlist proxy

> Originally written in German; translated to English 2026-11-30 (wording only, content unchanged).

**Status:** Accepted (2026-11-19) — implemented (`egress.py`, `fabrikant egress`, denied-log parser); references fixed 2026-12-02; amended 2026-12-10: one allowlist value per installation; amended 2026-12-14: builtin byte-counting proxy replaces tinyproxy (#284, ADR 0083)
**Affects:** security (prompt injection data exfiltration, OWASP ASI01/ASI05), agent containers, deployment.

## Context

Agent processes have free access to the internet: a successful prompt injection can
exfiltrate data (HTTP/DNS tunneling), call arbitrary APIs or read cloud metadata
(`169.254.169.254` — e.g. IAM roles on a cloud VM). Prompt-based defense
is not enough (OWASP: injection cannot be fully prevented) — the control has to sit in
the platform. ADR 0050 (env allowlist) limits *what* there is to steal; this
ADR limits *where* it can go.

## Overview

Agent containers are attached to the `internal` network `fabrikant-sandbox` without direct internet access;
all egress goes through the Tinyproxy in the `fabrikant-egress` network, which only reaches the
allowlist. Rejected destinations end up in the denied log.

```mermaid
flowchart LR
    A["agent container (fabrikant-sandbox, internal — no direct internet access)"] --> P["Tinyproxy container (fabrikant-egress, default deny)"]
    H["host clients (via published port)"] --> P
    P -- "allowed domain (allowlist: github.com, api.anthropic.com, …)" --> I["internet (allowlist only)"]
    P -- "domain not allowed" --> D["denial (Proxying refused) → denied log (injection signal)"]
```

## Decision

- **Network topology (Docker):** two networks — `fabrikant-egress` (bridge, with
  internet; the proxy container lives here) and `fabrikant-sandbox` (`internal` — no direct
  internet access; agent containers are attached here). `ensure_networks` creates them **and checks
  existing ones** (`internal` and subnet must match, otherwise error — a foreign, non-internal
  `fabrikant-sandbox` would be a silent isolation gap). Subnets are PINNED
  (`--subnet 172.27.0.0/16` / `--subnet 172.28.0.0/16`, overridable via
  `FABRIKANT_EGRESS_SUBNET`/`FABRIKANT_SANDBOX_SUBNET`) — the rendered
  `Allow` lines reference exactly these values.
- **Proxy:** Tinyproxy container (`fabrikant-egress-proxy`), image **pinned by digest**
  (`vimagick/tinyproxy`, tinyproxy 1.11.0 — config directives depend on the version; an
  update requires a test with the real proxy). Hardened like the agent containers
  (`--cap-drop ALL`, `no-new-privileges`, `--read-only`, memory/PID limit) and runs as
  the host uid:gid, so that it reads and writes config/filter/log as their owner (as root without
  `CAP_DAC_OVERRIDE`, an unreadable filter would silently block EVERYTHING and the log stayed empty).
  **Rootless Docker** (`docker info` reports `name=rootless`): there it runs as container `0:0`.
  In the user namespace of the rootless daemon, container root *is* the host user; the host uid inside
  the container would instead land on a subuid without access to the `0600` config (the proxy does not
  start). Without capabilities this root has no special rights (`egress.proxy_user`).
  Config and filter file are
  rendered by fabrikant (`egress.render_proxy_config`/`render_filter_file`) and
  mounted read-only. Default deny = `FilterDefaultDeny Yes` + filter FILE
  (`Filter` in the Tinyproxy config is a file path, not inline patterns; without
  `FilterDefaultDeny` Tinyproxy would allow EVERYTHING). Filter patterns are anchored
  POSIX EREs (`FilterExtended Yes`; `^([a-z0-9-]+\.)*github\.com$`) — exact + subdomains, but
  `github.com.attacker.net` does NOT match. `Allow` restricts the clients to the
  pinned bridge subnets (agents in the sandbox network; host clients via the published port
  come from the egress bridge network, not from 127.0.0.1).
- **Allowlist:** built-ins (`github.com` — incl. `api.github.com` as a subdomain,
  `models.dev`, `api.anthropic.com`, `api.openai.com`) + optional file
  (`FABRIKANT_EGRESS_ALLOWLIST_FILE`, template `deploy/egress-allowlist.txt`) + env
  (`FABRIKANT_EGRESS_ALLOWLIST`, comma-separated). Every entry is validated (host name with
  at least two labels; `com`, IP literals, paths, brackets are rejected) — fail-closed at
  start. `169.254.169.254` is not on the allowlist → unreachable.
- **CLI:** `fabrikant egress start|stop|status`. Start creates the networks idempotently,
  writes config + filter file (0600 to `state/egress/`) and starts the container. Then a
  health check verifies it (container running + proxy port responding, `egress.READY_TIMEOUT`);
  otherwise error with the container log, and the container is removed (no silently dead proxy).
- **Denied requests as an injection signal:** Tinyproxy logs denials as
  `Proxying refused on filtered domain "<target>"`; the source IP is in the corresponding
  `Connect` line (matched best effort via the file descriptor).
  `egress.parse_denied`/`collect_denied` (byte offset, complete lines only, dedup per
  reconciliation) make them evaluable; an unreadable log is an error, not silence.
  The target comes from the agent and is **untrusted** (control characters removed, length limited) —
  treat it further before alert/triage prompts. Connecting this to the alert pipeline (ADR 0025/0026)
  follows later.

## Consequences

- Data exfiltration from the agent container is limited to the allowlist. DNS tunneling: on
  `--internal` networks, resolving external names failed with Docker 29.9.2 (SERVFAIL);
  this **depends on the Docker version** and must be checked at deployment.
- Agent tools that need other domains (e.g. a model provider) must be added to the
  allowlist — a deliberate, audited decision instead of implicit reachability.
- Docker is from now on a Fabrikant requirement for agent operation (previously only optional, for
  SonarQube). The proxy itself is trivially small (the container's memory default).

## Residual risk

- **The shared `opencode serve` process is not protected:** it runs unsandboxed on the
  host with full network access and is the primary agent backend. The proxy only limits
  agents in `fabrikant-sandbox` (one-shot backends in the per-run sandbox, ADR 0054); the
  egress of `opencode serve` stays open without a deployment change.
- **Allowed domains are channels:** `github.com` including its subdomains (gist, API, uploads) permits,
  with the step's token, write access within that token's scope; the provider APIs
  (`api.anthropic.com`, `api.openai.com`) accept arbitrary text. The allowlist
  limits the destination, not the content. Keep token scopes small (ADR 0050).
- **Shared sandbox network:** concurrent agent containers in the same `fabrikant-sandbox` see
  each other (inter-container traffic is on; blocking it would also block the way to the
  proxy). One network per run is a possible follow-up.
- **The proxy** is a single point of failure and security-critical: image updates only by
  digest and with a test against the real proxy.

## Amendment 2026-12-10: one allowlist value per installation (#426)

On Kubernetes the allowlist was set in several places that could disagree (issue #239): the server's
`FABRIKANT_EGRESS_ALLOWLIST`, used for the pre-flight check of an LLM connection's endpoint host, and the steps
chart's proxy values.

1. **One value per installation feeds every consumer.** On Kubernetes that is the steps chart value
   `egressProxy.allowlist`, rendered once into a ConfigMap that the proxy's init container reads to render the
   filter. The chat proxy keeps its own list, `chat.allowlist`. On Docker it stays the server's
   `FABRIKANT_EGRESS_ALLOWLIST` (plus `FABRIKANT_EGRESS_ALLOWLIST_FILE`), which the proxy and the pre-flight
   check both read. Execution pods do not get the value: nothing in them reads it.
2. **The server's pre-flight reads the same value.** The endpoint-host check of an LLM connection runs on the
   server and asks the sandbox runtime where its proxy's allowlist comes from: on Kubernetes the runtime reads
   that ConfigMap through the Kubernetes API (the steps chart grants the server's account `get` on it alone; the
   value is reused for 30 s), on Docker it is the process env. The server's own `FABRIKANT_EGRESS_ALLOWLIST` is
   not consulted on Kubernetes. A missing or unreadable ConfigMap fails the check closed with a message naming
   it, as the proxy, whose init container needs it, does not start without it either. Hosts the pre-flight
   cannot know (a tool's download, an MCP server) still fail in the session with `ERR_PROXY_TUNNEL: 403
   Filtered`; fabrikant appends a hint naming the setting and how to apply it (`helm upgrade` on Kubernetes,
   `fabrikant egress start` on Docker), plus the host when known.
3. **The one value is the installation's baseline.** It does not rule out future scoped, additive grants on top
   of it (a host allowed for one run, for one spec or loop, or ad hoc through a decision request). They are not
   implemented; #431 tracks them.

## Amendment 2026-12-14: builtin byte-counting proxy replaces tinyproxy (#284, ADR 0083)

Issue #284 requires egress **bytes** per host exported (proxy side). Tinyproxy logs requests and
refusals but no transfer sizes, and neither its aggregate stats endpoint nor a flow tap attributes
bytes per host, so the data plane changed — the allowlist control itself did not:

- **Proxy:** `fabrikant.egress_proxy`, a stdlib-only forward proxy in this repository (reviewed and
  tested with every release, like the rest of fabrikant). It reads the same rendered
  `tinyproxy.conf`/`filter.txt` pair (Port, ConnectPorts 80/443, `Allow` client subnets,
  `FilterDefaultDeny Yes`; each anchored filter ERE names one allowed domain = exact host plus
  subdomains, derived by `domain_from_filter_pattern`), refuses to start without the default-deny
  filter, answers refusals with `403 Filtered`, and accepts only the rendered destination ports
  for otherwise allowed hosts.
- **Log:** unchanged format (`Connect`/`Request`/`Established connection`/`Proxying refused`
  lines), so `parse_denied`/`collect_denied` work as before; on close it additionally logs
  `Closed connection to host "…": N bytes received, M bytes sent`, the relayed payload counted in
  the proxy's relay loop (handshake replies excluded) — the source of
  `fabrikant_egress_bytes_total` (ADR 0083).
- **Deployment:** the container is a bare `python:3.12-slim` (`FABRIKANT_EGRESS_IMAGE` /
  chart `egressProxy.image`; pin by digest there if your policy requires it — no digest is
  fabricated in the default) running the mounted/copied single-file script with the same
  hardening as before (`--cap-drop ALL`, `no-new-privileges`, `--read-only`, memory/PID limits;
  Kubernetes pod security unchanged). The script is standalone (no package imports), so the
  Docker mount needs no installed package in the proxy image.
- **Unchanged:** networks/subnets and their pinning, the allowlist semantics and validation,
  the denied-as-injection-signal logging, and the health check in `fabrikant egress start`.
