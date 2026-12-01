#!/usr/bin/env bash
# Throwaway kind cluster for the Kubernetes tests (ADR 0075 decision 12.1, docs/ci.md).
#
#   scripts/kind-cluster.sh up <cluster> <namespace> <image>   create it, load the image, create the namespace
#   scripts/kind-cluster.sh down <cluster>                      delete it
#
# The cluster uses Calico instead of kind's default network plugin, so NetworkPolicies are enforced. The test
# namespace enforces the `restricted` Pod Security Standard: every execution pod must meet it. Needs docker,
# kind and kubectl on PATH; nothing outside the cluster is changed except the kubeconfig context `kind-<cluster>`.
set -euo pipefail

# Pinned: the kind node image by digest (kind v0.33.0 release notes), Calico by release.
NODE_IMAGE="kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
CALICO_VERSION="v3.33.1"
CALICO_MANIFEST="https://raw.githubusercontent.com/projectcalico/calico/${CALICO_VERSION}/manifests/calico.yaml"
POD_SUBNET="192.168.0.0/16"  # Calico's default pool
WAIT="300s"

up() {
  local cluster="$1" namespace="$2" image="$3"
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
  kind load docker-image "$image" --name "$cluster"
  kubectl --context "$ctx" create namespace "$namespace"
  kubectl --context "$ctx" label namespace "$namespace" pod-security.kubernetes.io/enforce=restricted
}

down() {
  kind delete cluster --name "$1"
}

case "${1:-}" in
  up) shift; up "$@" ;;
  down) shift; down "$@" ;;
  *) echo "usage: $0 up <cluster> <namespace> <image> | down <cluster>" >&2; exit 2 ;;
esac
