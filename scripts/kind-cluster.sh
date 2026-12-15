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
CHART="$(cd "$(dirname "$0")/.." && pwd)/deploy/helm/fabrikant-steps"
RELEASE="steps"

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

down() {
  kind delete cluster --name "$1"
}

case "${1:-}" in
  up) shift; up "$@" ;;
  create) shift; create "$@" ;;
  load) shift; load "$@" ;;
  isolate) shift; isolate "$@" ;;
  down) shift; down "$@" ;;
  *) echo "usage: $0 up <cluster> <namespace> <image>... | create <cluster> | load <cluster> <namespace> <image>... | isolate <cluster> <namespace> <open-namespace> <fabrikant-image> <installation> | down <cluster>" >&2; exit 2 ;;
esac
