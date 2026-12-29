# fabrikant-steps

The step namespace of fabrikant's Kubernetes sandbox runtime (`FABRIKANT_SANDBOX_RUNTIME=kubernetes`, ADR 0075
stage 1). The fabrikant server creates one pod per execution (agent session or sandboxed shell step) in this
namespace; this chart makes sure those pods can reach nothing but the egress proxy.

It installs:

- the **egress proxy** (tinyproxy with the default-deny allowlist of ADR 0051; its rules are rendered by
  `fabrikant.egress`, as for the Docker sandbox),
- **NetworkPolicies**: default deny for every pod of the namespace; execution pods may only reach the proxy (no
  DNS, no Kubernetes API, no cloud metadata, no LAN); the proxy reaches DNS and the internet on 443 (and 80 unless
  `egressProxy.httpsOnly: true`) except
  private and link-local ranges (`egressProxy.privateHosts` is the one opt-in: listed private CIDRs — RFC1918
  ranges only — on listed ports, for the proxy pods only; see [security](../../../docs/security.md)),
- a **Role** for the accounts that create execution pods (`executor.serviceAccounts`): pods and `pods/exec` in
  this namespace, and `get` on the egress allowlist ConfigMap (the server's endpoint-host check reads it), nothing
  else,
- a `helm test` pod that checks from inside the namespace that blocked traffic is blocked,
- with `limitRange.enabled`, an optional **LimitRange** capping container CPU/memory at `limitRange.max` in this
  namespace (so per-project `sandbox:` overrides stay within a deployment ceiling; off by default),
- with `memoryGateway.enabled`, the optional **memory gateway** (ADR 0095 preview) next to the proxy: a Deployment
  and Service for memory reads plus NetworkPolicies (sandbox pods may reach its port only; it reaches only the
  server and the cluster DNS). Its `FABRIKANT_MEMORY_GATEWAY_TOKEN` is a `secretKeyRef` (`memoryGateway.tokenSecret`),
  never a value; see
  [docs/memory.md](../../../docs/memory.md#memory-gateway-preview-on-kubernetes),
- with `chat.enabled`, the **chat profile** (ADR 0078 "Chat copilot"): a second proxy whose allowlist is only the
  chat CLIs' API hosts and the server's chat MCP listener (`chat.mcpUrl`), NetworkPolicies that let chat pods
  (component `chat-sandbox`) reach only that proxy and that proxy reach only DNS, the internet on 443 (and 80 unless
  `chat.httpsOnly: true`) and the
  listener's port on the server pods, and a second `helm test` pod that also proves the step proxy unreachable and
  the listener reachable (it answers 401 without a token). Step pods cannot reach the chat proxy or the listener.
  One proxy per profile, not one proxy with per-client allowlists: tinyproxy has one filter per instance, and two
  policies are easier to check. Set `chatMcp.enabled` in the server chart to match.

The execution pods themselves start with an **isolation gate** (an init container of the server's pod manifest):
it waits until the Kubernetes API is unreachable and the proxy reachable, checks that metadata, the internet and
DNS are blocked, and fails the pod otherwise, before any untrusted code runs.

**Allowlist changes — one place, one restart.** `egressProxy.allowlist` is the installation's one egress
allowlist (`chat.allowlist` for the chat proxy). Add a host there and run `helm upgrade`: the values are hashed
into a pod annotation, so the proxy restarts by itself and renders its filter from the new list. Execution pods
need no restart. The server checks an LLM connection's endpoint host against the same ConfigMap (read through
the API, reused for 30 s), so a missing endpoint host fails when the connection is resolved; any other refused
host fails inside the session with `ERR_PROXY_TUNNEL: 403 Filtered`, and fabrikant appends a hint naming this value
(ADR 0051, amendment 2026-12-10). See [operations](../../../docs/operations.md).

**Connection cap.** `egressProxy.maxClients` (default 50, tinyproxy `MaxClients`) caps the proxy's concurrent
client connections; the chat proxy uses the same value. Parallel dependency downloads inside sandboxed steps
(e.g. `uv` resolving packages) open ~20 connections per sync on top of the agent session's own — if the cap is
exhausted the proxy refuses new connections and such steps stall without output until their step timeout. Raise
the value when steps fetch dependencies in parallel; like the allowlist it is hashed into the pod annotation, so
`helm upgrade` restarts the proxy with the new cap.

**HTTPS-only egress.** `egressProxy.httpsOnly: true` (and `chat.httpsOnly: true` for the chat proxy) drops
`ConnectPort 80`: the proxy renders only `ConnectPort 443` (no CONNECT tunnel to port 80) and its NetworkPolicy
allows only TCP 443, which also blocks plain HTTP on port 80 (the default keeps 80 and 443). `helm test` then also
asserts that CONNECT to port 80 is refused. DNS and the chat MCP listener are unaffected.

**Idle timeout.** `egressProxy.idleTimeout` (default 600 s, tinyproxy `Timeout`, 1-86400) closes proxied
connections that stay idle that long; both proxies use it. It does not touch step timeouts. See the
[idle-timeout section in operations](../../../docs/operations.md#egress-proxy-idle-timeout) before changing it.

## Requirements

- Kubernetes 1.30 or later.
- A network plugin that **enforces NetworkPolicies** (Calico, Cilium, the k3s default, …). Without one the gate
  fails every execution pod; `helm test` shows it.
- A namespace of its own that holds **no Secrets** (whoever may create pods in a namespace can mount its
  Secrets), labelled to enforce the `restricted` Pod Security Standard:

  ```bash
  kubectl create namespace fabrikant-steps
  kubectl label namespace fabrikant-steps pod-security.kubernetes.io/enforce=restricted
  ```

## Install

```bash
helm install steps deploy/helm/fabrikant-steps -n fabrikant-steps \
  --set installation=default \
  --set image.digest=sha256:<digest of ghcr.io/didaskomathetes/fabrikant> \
  --set 'executor.serviceAccounts[0].name=fabrikant' --set 'executor.serviceAccounts[0].namespace=fabrikant'
helm test steps -n fabrikant-steps
```

Then configure the server (the chart's notes print these):

| Variable | Value |
|---|---|
| `FABRIKANT_SANDBOX` | `1` |
| `FABRIKANT_SANDBOX_RUNTIME` | `kubernetes` (the server needs the extra `fabrikant[k8s]`) |
| `FABRIKANT_SANDBOX_IMAGE` | the agent sandbox image, pinned by digest |
| `FABRIKANT_K8S_NAMESPACE` | this namespace |
| `FABRIKANT_K8S_INSTALLATION` | `installation` of this chart |
| `FABRIKANT_K8S_PROXY_URL` | `http://<proxy service>.<namespace>.svc:8888`; a server outside the cluster uses the service's cluster IP |
| `FABRIKANT_K8S_GATE_IMAGE` | an image with `python3`, pinned by digest (e.g. the fabrikant image) |

The server resolves the proxy's name itself and gives the pods its address: they have no DNS.

## Values

Every value with type, default and description: [Helm values](../../../docs/helm-values.md) (generated).

## Limits

- No admission policy yet: the executor Role may create any pod in this namespace. The `restricted` Pod Security
  Standard of the namespace forbids privileged pods, host namespaces and host paths; an image allowlist and a
  required "no ServiceAccount token" are not enforced by the cluster (#140). The optional `limitRange.enabled`
  caps container CPU/memory in this namespace when enabled.
- The proxy allows HTTP CONNECT to allowlisted domains on 443 (and 80 unless `egressProxy.httpsOnly: true`); what
  goes through it is not inspected.
- Per-pod process limits come from the node (`podPidsLimit`), not from fabrikant.
