# fabrikant-steps

The step namespace of fabrikant's Kubernetes sandbox runtime (`FABRIKANT_SANDBOX_RUNTIME=kubernetes`, ADR 0075
stage 1). The fabrikant server creates one pod per execution (agent session or sandboxed shell step) in this
namespace; this chart makes sure those pods can reach nothing but the egress proxy.

It installs:

- the **egress proxy** (tinyproxy with the default-deny allowlist of ADR 0051; its rules are rendered by
  `fabrikant.egress`, as for the Docker sandbox),
- **NetworkPolicies**: default deny for every pod of the namespace; execution pods may only reach the proxy (no
  DNS, no Kubernetes API, no cloud metadata, no LAN); the proxy reaches DNS and the internet on 80/443 except
  private and link-local ranges,
- a **Role** for the accounts that create execution pods (`executor.serviceAccounts`): pods and `pods/exec` in
  this namespace, nothing else,
- a `helm test` pod that checks from inside the namespace that blocked traffic is blocked,
- with `chat.enabled`, the **chat profile** (ADR 0078 "Chat copilot"): a second proxy whose allowlist is only the
  chat CLIs' API hosts and the server's chat MCP listener (`chat.mcpUrl`), NetworkPolicies that let chat pods
  (component `chat-sandbox`) reach only that proxy and that proxy reach only DNS, the internet on 80/443 and the
  listener's port on the server pods, and a second `helm test` pod that also proves the step proxy unreachable and
  the listener reachable (it answers 401 without a token). Step pods cannot reach the chat proxy or the listener.
  One proxy per profile, not one proxy with per-client allowlists: tinyproxy has one filter per instance, and two
  policies are easier to check. Set `chatMcp.enabled` in the server chart to match.

The execution pods themselves start with an **isolation gate** (an init container of the server's pod manifest):
it waits until the Kubernetes API is unreachable and the proxy reachable, checks that metadata, the internet and
DNS are blocked, and fails the pod otherwise, before any untrusted code runs.

**Allowlist changes — one place, one restart.** `egressProxy.allowlist` (and `chat.allowlist`) is the only list
to change: the chart renders `egressProxy.allowlist` once into the ConfigMap `<installation-slug>-<hash>-egress-allowlist`
(the name `fabrikant.k8s.manifests.allowlist_configmap` computes from `FABRIKANT_K8S_INSTALLATION`; both sides
normalize it — lowercase, `_` and other punctuation become `-` — and append a short hash of the raw
installation, so it is always a valid DNS-1123 name and installations differing only in case or punctuation
cannot share one — ADR 0082), and the
proxy's init container — which renders the filter at start — and every execution pod read that one key. The
execution pods' env, the proxy filter and the init container therefore carry the same value and cannot
disagree; a host missing in the filter fails inside the session with `ERR_PROXY_TUNNEL: 403 Filtered`, and
fabrikant appends the refused host (where it knows one) and the setting that controls it to that error. Add a
host to the chart value and run `helm upgrade`: the values are hashed into a pod annotation, so the proxy pod
restarts by itself (its filter is rendered once at start) — that is the only restart; the next execution pods
pick the value up at creation. The server does not carry the ConfigMap value, so its endpoint-host check is
skipped on Kubernetes (ADR 0081) — the refusal inside the session is where a missing host shows up. See
[operations](../../../docs/operations.md).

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
  required "no ServiceAccount token" are not enforced by the cluster (#140).
- The proxy allows HTTP CONNECT to allowlisted domains on 80/443; what goes through it is not inspected.
- Per-pod process limits come from the node (`podPidsLimit`), not from fabrikant.
