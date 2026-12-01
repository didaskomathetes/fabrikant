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
- a `helm test` pod that checks from inside the namespace that blocked traffic is blocked.

The execution pods themselves start with an **isolation gate** (an init container of the server's pod manifest):
it waits until the Kubernetes API is unreachable and the proxy reachable, checks that metadata, the internet and
DNS are blocked, and fails the pod otherwise, before any untrusted code runs.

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

| Value | Default | Meaning |
|---|---|---|
| `installation` | `default` | `FABRIKANT_K8S_INSTALLATION` of the server; the label the policies select |
| `image.repository`, `image.tag`, `image.digest` | the fabrikant image of the chart's `appVersion` | renders the proxy rules and runs `helm test`; pin it by digest |
| `egressProxy.allowlist` | `[]` | domains in addition to the built-in allowlist |
| `egressProxy.image` | the pinned tinyproxy image of the Docker sandbox | |
| `networkPolicy.dns` | `kube-system` / `k8s-app: kube-dns` | where the proxy resolves names |
| `networkPolicy.blockedCidrs` | private, loopback, link-local, benchmarking, multicast and reserved ranges | what the proxy may not reach |
| `networkPolicy.proxyExtraEgress` | `[]` | further egress rules of the proxy (e.g. a model server in your network) |
| `executor.serviceAccounts` | `[]` | accounts bound to the executor Role (`name`, `namespace`) |
| `imagePullSecrets`, `runAsUser`, `runAsGroup` | | as usual |

## Limits

- No admission policy yet: the executor Role may create any pod in this namespace. The `restricted` Pod Security
  Standard of the namespace forbids privileged pods, host namespaces and host paths; an image allowlist and a
  required "no ServiceAccount token" are not enforced by the cluster (#140).
- The proxy allows HTTP CONNECT to allowlisted domains on 80/443; what goes through it is not inspected.
- Per-pod process limits come from the node (`podPidsLimit`), not from fabrikant.
