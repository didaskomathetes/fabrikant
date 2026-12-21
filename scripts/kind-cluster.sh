#!/usr/bin/env bash
# Throwaway kind cluster for the Kubernetes tests (ADR 0075 decision 12.1, docs/ci.md).
#
#   scripts/kind-cluster.sh up <cluster> <namespace> <image>...
#       create it, load the images, create the test namespace (`create`, then `load`)
#   scripts/kind-cluster.sh create <cluster>
#       create it and wait until it is ready; needs no image, so the CI builds them meanwhile
#   scripts/kind-cluster.sh load <cluster> <namespace> <image>...
#       load the images, create the test namespace
#   scripts/kind-cluster.sh isolate <cluster> <namespace> <open-namespace> <fabrikant-image> <installation>
#       install the step namespace chart (deploy/helm/fabrikant-steps) into <namespace>, check it with `helm test`,
#       create <open-namespace> without its NetworkPolicies, and print FABRIKANT_TEST_K8S_PROXY_URL=<url>
#   scripts/kind-cluster.sh app <cluster> <namespace> <release> <step-namespace> <fabrikant-image> <sandbox-image> [installation] [token]
#       create the persistent volumes for the chart (kind has no dynamic provisioner), install the fabrikant chart
#       (server and dispatcher) with the Kubernetes sandbox runtime on, grant the run Job ServiceAccount the step
#       namespace Role, expose the server Service on APP_NODE_PORT (mapped to 127.0.0.1:APP_NODE_PORT on the host by
#       `create`; override with APP_NODE_PORT=<port> for both), and print FABRIKANT_TEST_K8S_APP_*=<value>
#   scripts/kind-cluster.sh down <cluster>
#       delete it
#
# The cluster uses Calico instead of kind's default network plugin, so NetworkPolicies are enforced. The test
# namespaces enforce the `restricted` Pod Security Standard: every execution pod must meet it. Needs docker,
# kind, kubectl and helm on PATH; nothing outside the cluster is changed except the kubeconfig context
# `kind-<cluster>`.
set -euo pipefail

# Pinned: the kind node image by digest (kind v0.33.0 release notes), Calico by release.
NODE_IMAGE="kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
CALICO_VERSION="v3.33.1"
CALICO_MANIFEST="https://raw.githubusercontent.com/projectcalico/calico/${CALICO_VERSION}/manifests/calico.yaml"
POD_SUBNET="192.168.0.0/16"  # Calico's default pool
WAIT="300s"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CHART="$ROOT/deploy/helm/fabrikant-steps"
APP_CHART="$ROOT/deploy/helm/fabrikant"
RELEASE="steps"
# The server Service's node port, mapped to the same port on the host's loopback by the cluster config: the tests
# reach the server there instead of through `kubectl port-forward`, which dies whenever the server Pod is replaced.
# Override it (30000-32767, the same value for `create` and `app`) to run a second cluster on one host.
APP_NODE_PORT="${APP_NODE_PORT:-30821}"
APP_HEALTH_SECONDS=60

restricted_namespace() {
  kubectl --context "$1" create namespace "$2" >/dev/null
  kubectl --context "$1" label namespace "$2" pod-security.kubernetes.io/enforce=restricted >/dev/null
}

create() {
  local cluster="$1"
  local ctx="kind-${cluster}"
  kind create cluster --name "$cluster" --image "$NODE_IMAGE" --wait 0s --config - <<EOF
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
networking:
  disableDefaultCNI: true
  podSubnet: "${POD_SUBNET}"
nodes:
  - role: control-plane
    extraPortMappings:
      - containerPort: ${APP_NODE_PORT}
        hostPort: ${APP_NODE_PORT}
        listenAddress: "127.0.0.1"
        protocol: TCP
EOF
  kubectl --context "$ctx" apply -f "$CALICO_MANIFEST" >/dev/null
  kubectl --context "$ctx" -n kube-system rollout status daemonset/calico-node --timeout "$WAIT"
  kubectl --context "$ctx" -n kube-system rollout status deployment/calico-kube-controllers --timeout "$WAIT"
  kubectl --context "$ctx" wait --for=condition=Ready nodes --all --timeout "$WAIT"
}

load() {
  local cluster="$1" namespace="$2"
  shift 2
  kind load docker-image "$@" --name "$cluster"
  restricted_namespace "kind-${cluster}" "$namespace"
}

up() {
  create "$1"
  load "$@"
}

isolate() {
  local cluster="$1" namespace="$2" open="$3" image="$4" installation="$5"
  local ctx="kind-${cluster}"
  helm --kube-context "$ctx" install "$RELEASE" "$CHART" --namespace "$namespace" --wait --timeout "$WAIT" \
    --set installation="$installation" --set image.repository="${image%:*}" --set image.tag="${image##*:}" \
    --set image.pullPolicy=IfNotPresent >&2
  helm --kube-context "$ctx" test "$RELEASE" --namespace "$namespace" --logs >&2
  restricted_namespace "$ctx" "$open"
  local ip port
  ip=$(kubectl --context "$ctx" -n "$namespace" get service "${RELEASE}-fabrikant-steps-egress-proxy" -o jsonpath='{.spec.clusterIP}')
  port=$(kubectl --context "$ctx" -n "$namespace" get service "${RELEASE}-fabrikant-steps-egress-proxy" -o jsonpath='{.spec.ports[0].port}')
  echo "FABRIKANT_TEST_K8S_PROXY_URL=http://${ip}:${port}"
}

# Static hostPath volumes backing the chart's two claims (kind has no default storage provisioner):
# - the data claim, named by the `fabrikant.claimName` helper (deploy/helm/fabrikant/templates/_helpers.tpl,
#   rendered in templates/pvc.yaml): default `<fullname>-data`;
# - the PostgreSQL StatefulSet's `volumeClaimTemplate` named `data` (templates/postgresql.yaml), which Kubernetes
#   turns into PVC `<template>-<statefulset>-0`: `data-<fullname>-postgresql-0`.
# A rename in either chart source would only surface here as a helm --wait timeout.
# The directories live in the (single-node) kind node and are world-writable for the non-root server/PostgreSQL
# users.
app_volumes() {
  local cluster="$1" namespace="$2" fullname="$3"
  local ctx="kind-${cluster}"
  local data="/var/local/fabrikant/${namespace}/${fullname}-data"
  local postgres="/var/local/fabrikant/${namespace}/${fullname}-postgres"
  local node
  node=$(kind get nodes --name "$cluster" | head -n1)
  docker exec "$node" mkdir -p "$data" "$postgres"
  docker exec "$node" chmod 0777 "$data" "$postgres"
  kubectl --context "$ctx" apply -f - <<EOF >/dev/null
apiVersion: v1
kind: PersistentVolume
metadata:
  name: ${namespace}-${fullname}-data
spec:
  capacity:
    storage: 10Gi
  accessModes: [ReadWriteOnce]
  persistentVolumeReclaimPolicy: Retain
  claimRef:
    namespace: ${namespace}
    name: ${fullname}-data
  hostPath:
    path: ${data}
    type: DirectoryOrCreate
---
apiVersion: v1
kind: PersistentVolume
metadata:
  name: ${namespace}-${fullname}-postgres
spec:
  capacity:
    storage: 10Gi
  accessModes: [ReadWriteOnce]
  persistentVolumeReclaimPolicy: Retain
  claimRef:
    namespace: ${namespace}
    name: data-${fullname}-postgresql-0
  hostPath:
    path: ${postgres}
    type: DirectoryOrCreate
EOF
}

# Fail loudly when the server does not answer on the host: a cluster created before the port mapping existed
# (or another process on the port) would otherwise print a URL that refuses every connection.
wait_app_url() {
  local url="$1" waited=0
  until curl -sf -o /dev/null "${url}/api/health"; do
    if (( waited >= APP_HEALTH_SECONDS )); then
      echo "the server does not answer on ${url}/api/health after ${APP_HEALTH_SECONDS}s; was the cluster created" \
        "by this script's create (port mapping ${APP_NODE_PORT})?" >&2
      return 1
    fi
    sleep 1
    waited=$((waited + 1))
  done
}

app() {
  local cluster="$1" namespace="$2" release="$3" step_ns="$4" image="$5" sandbox_image="$6" installation="${7:-test}" token="${8:-e2e-token}"
  local ctx="kind-${cluster}"
  restricted_namespace "$ctx" "$namespace"
  kubectl --context "$ctx" -n "$namespace" create secret generic "${release}-e2e-env" \
    --from-literal=FABRIKANT_TOKEN="$token" --dry-run=client -o yaml | kubectl --context "$ctx" apply -f - >/dev/null
  local fullname="$release"
  # Mirrors the default nameOverride/fullnameOverride case of `fabrikant.fullname`
  # (deploy/helm/fabrikant/templates/_helpers.tpl); keep the two in sync.
  case "$release" in *fabrikant*) ;; *) fullname="${release}-fabrikant" ;; esac
  app_volumes "$cluster" "$namespace" "$fullname"
  local run_sa="${fullname}-run-job"
  helm --kube-context "$ctx" upgrade --install "$release" "$APP_CHART" --namespace "$namespace" --wait --timeout "$WAIT" \
    --set "image.repository=${image%:*}" --set "image.tag=${image##*:}" --set image.pullPolicy=IfNotPresent \
    --set existingSecret="${release}-e2e-env" --set dispatcher.enabled=true \
    --set service.type=NodePort --set service.nodePort="$APP_NODE_PORT" \
    --set sandbox.kubernetes.enabled=true --set sandbox.kubernetes.namespace="$step_ns" \
    --set sandbox.kubernetes.installation="$installation" --set sandbox.kubernetes.image="$sandbox_image" \
    --set sandbox.kubernetes.gateImage="$image" >&2
  helm --kube-context "$ctx" upgrade "$RELEASE" "$CHART" --namespace "$step_ns" --reuse-values \
    --set "executor.serviceAccounts[0].name=$run_sa" --set "executor.serviceAccounts[0].namespace=$namespace" >&2
  wait_app_url "http://127.0.0.1:${APP_NODE_PORT}"
  echo "FABRIKANT_TEST_K8S_APP_NAMESPACE=$namespace"
  echo "FABRIKANT_TEST_K8S_APP_RELEASE=$release"
  echo "FABRIKANT_TEST_K8S_APP_TOKEN=$token"
  echo "FABRIKANT_TEST_K8S_APP_URL=http://127.0.0.1:${APP_NODE_PORT}"
}

down() {
  kind delete cluster --name "$1"
}

case "${1:-}" in
  up) shift; up "$@" ;;
  create) shift; create "$@" ;;
  load) shift; load "$@" ;;
  isolate) shift; isolate "$@" ;;
  app) shift; app "$@" ;;
  down) shift; down "$@" ;;
  *) echo "usage: $0 up <cluster> <namespace> <image>... | create <cluster> | load <cluster> <namespace> <image>... | isolate <cluster> <namespace> <open-namespace> <fabrikant-image> <installation> | app <cluster> <namespace> <release> <step-namespace> <fabrikant-image> <sandbox-image> [installation] [token] | down <cluster>" >&2; exit 2 ;;
esac
