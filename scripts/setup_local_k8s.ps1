#Requires -Version 5.1
<#
.SYNOPSIS
    Bootstraps a local kind Kubernetes cluster for the GitOps Self-Healing Assistant.
#>
$ErrorActionPreference = "Stop"

$ClusterName = "gitops-self-heal"
$ImageName = "checkout-service:1.0.0"

Write-Host "[1/4] Checking prerequisites (kind, docker, kubectl)..." -ForegroundColor Cyan
foreach ($cmd in @("kind", "docker", "kubectl")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        throw "Required CLI '$cmd' not found in PATH."
    }
}

$existing = kind get clusters
if ($existing -notcontains $ClusterName) {
    Write-Host "[2/4] Creating kind cluster '$ClusterName'..." -ForegroundColor Cyan
    kind create cluster --name $ClusterName
} else {
    Write-Host "[2/4] kind cluster '$ClusterName' already exists." -ForegroundColor Yellow
}

Write-Host "[3/4] Building and loading $ImageName into kind..." -ForegroundColor Cyan
docker build -t $ImageName ./apps/checkout-service
kind load docker-image $ImageName --name $ClusterName

Write-Host "[4/4] Applying Kubernetes manifests..." -ForegroundColor Cyan
kubectl create namespace production --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f ./k8s/apps/checkout-service/deployment.yaml
kubectl apply -f ./k8s/apps/checkout-service/service.yaml

Write-Host "Local kind cluster ready! Run 'kubectl get pods -n production' to verify." -ForegroundColor Green
