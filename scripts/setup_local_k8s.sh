#!/usr/bin/env bash
# Bootstraps a local kind Kubernetes cluster for the GitOps Self-Healing Assistant (macOS/Linux).
set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-gitops-self-heal}"
IMAGE_NAME="${IMAGE_NAME:-checkout-service:1.0.0}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "[1/4] Checking prerequisites (kind, docker, kubectl)..."
for cmd in kind docker kubectl; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: Required CLI '$cmd' not found in PATH." >&2
    exit 1
  fi
done

if ! kind get clusters | grep -Fxq "$CLUSTER_NAME"; then
  echo "[2/4] Creating kind cluster '$CLUSTER_NAME'..."
  kind create cluster --name "$CLUSTER_NAME"
else
  echo "[2/4] kind cluster '$CLUSTER_NAME' already exists."
fi

echo "[3/4] Building and loading '$IMAGE_NAME' into kind..."
docker build -t "$IMAGE_NAME" "$REPO_ROOT/apps/checkout-service"
kind load docker-image "$IMAGE_NAME" --name "$CLUSTER_NAME"

echo "[4/4] Applying Kubernetes manifests..."
kubectl create namespace production --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f "$REPO_ROOT/k8s/apps/checkout-service/deployment.yaml"
kubectl apply -f "$REPO_ROOT/k8s/apps/checkout-service/service.yaml"

echo "Local kind cluster ready! Run 'kubectl get pods -n production' to verify."
