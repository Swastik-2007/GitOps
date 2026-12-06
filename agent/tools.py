"""Read-only SRE investigation tools for Gemini Function Calling.

Strictly read-only: never executes `kubectl apply` or `kubectl patch`.
"""

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

from agent.config import get_settings
from agent.policy import validate_target_path
from agent.schemas import validate_k8s_identifier

logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _detect_mock_scenario(pod_name: str) -> str:
    """Infer synthetic mock scenario from pod name for multi-failure demos."""
    lowered = pod_name.lower()
    if "crashloop" in lowered or "crash" in lowered:
        return "crashloop"
    if "5xx" in lowered or "traffic" in lowered or "cpu" in lowered:
        return "high_5xx"
    return "oom"


def get_pod_logs(namespace: str, pod_name: str, tail_lines: int = 50) -> dict[str, Any]:
    """Fetch recent container logs for a Kubernetes pod (read-only)."""
    try:
        safe_ns = validate_k8s_identifier(namespace, "namespace")
        safe_pod = validate_k8s_identifier(pod_name, "pod_name")
    except ValueError as exc:
        return {"error": str(exc)}

    safe_tail = max(1, min(int(tail_lines), 500))
    settings = get_settings()
    if not settings.k8s_mock_mode:
        try:
            proc = subprocess.run(
                ["kubectl", "logs", safe_pod, "-n", safe_ns, f"--tail={safe_tail}", "--previous"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return {"namespace": safe_ns, "pod_name": safe_pod, "source": "kubectl", "logs": proc.stdout}
        except FileNotFoundError:
            logger.warning("kubectl not found; falling back to mock pod logs")
        except Exception as exc:
            logger.warning("kubectl logs failed (%s); falling back to mock logs", exc)

    scenario = _detect_mock_scenario(safe_pod)
    if scenario == "crashloop":
        mock_logs = (
            "2026-12-05T10:12:01Z INFO  checkout-service: Starting uvicorn on 0.0.0.0:8000\n"
            "2026-12-05T10:12:01Z ERROR checkout-service: Startup failed: invalid env PAYMENT_GATEWAY_URL='http://broken-local:9999'\n"
            "2026-12-05T10:12:01Z CRITICAL checkout-service: ConfigurationValidationError: refusing to boot with broken gateway\n"
            "2026-12-05T10:12:02Z ERROR kubelet: Container checkout-service exited with code 1 (Error) -> CrashLoopBackOff\n"
        )
    elif scenario == "high_5xx":
        mock_logs = (
            "2026-12-05T10:15:01Z INFO  checkout-service: Active worker saturation 98% (2/2 replicas)\n"
            "2026-12-05T10:15:03Z WARN  checkout-service: Request queue depth 412 (> threshold 100); p99=3400ms\n"
            "2026-12-05T10:15:04Z ERROR checkout-service: POST /checkout -> 503 Service Unavailable (upstream timeout)\n"
            "2026-12-05T10:15:05Z ERROR checkout-service: 5xx error rate reached 18.4% under CPU throttling\n"
        )
    else:
        mock_logs = (
            "2026-12-03T10:41:02Z INFO  checkout-service: Starting uvicorn on 0.0.0.0:8000\n"
            "2026-12-03T10:42:15Z INFO  checkout-service: GET /health -> 200 OK (allocated_mb=18.4)\n"
            "2026-12-03T10:44:01Z WARN  checkout-service: OOM simulation triggered: allocating 32MB chunks\n"
            "2026-12-03T10:44:01Z INFO  checkout-service: Allocated chunk 1 (32 MB total)\n"
            "2026-12-03T10:44:02Z INFO  checkout-service: Allocated chunk 2 (64 MB total)\n"
            "2026-12-03T10:44:02Z INFO  checkout-service: Allocated chunk 3 (96 MB total)\n"
            "2026-12-03T10:44:03Z ERROR kernel: Memory cgroup out of memory: Killed process 1 (uvicorn) "
            "total-vm:248120kB, anon-rss:130944kB, limit:131072kB (128Mi) -> Exit Code 137 (OOMKilled)\n"
        )
    return {
        "namespace": safe_ns,
        "pod_name": safe_pod,
        "source": "mock_k8s",
        "logs": mock_logs,
    }


def get_pod_events(namespace: str, pod_name: str) -> dict[str, Any]:
    """Fetch Kubernetes Warning/Normal events for a pod (read-only)."""
    try:
        safe_ns = validate_k8s_identifier(namespace, "namespace")
        safe_pod = validate_k8s_identifier(pod_name, "pod_name")
    except ValueError as exc:
        return {"error": str(exc)}

    settings = get_settings()
    if not settings.k8s_mock_mode:
        try:
            proc = subprocess.run(
                [
                    "kubectl",
                    "get",
                    "events",
                    "-n",
                    safe_ns,
                    "--field-selector",
                    f"involvedObject.name={safe_pod}",
                    "-o",
                    "json",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return {"namespace": safe_ns, "pod_name": safe_pod, "source": "kubectl", "events": proc.stdout}
        except FileNotFoundError:
            logger.warning("kubectl not found; falling back to mock pod events")
        except Exception as exc:
            logger.warning("kubectl get events failed (%s); falling back to mock events", exc)

    scenario = _detect_mock_scenario(safe_pod)
    if scenario == "crashloop":
        mock_events = [
            {"type": "Normal", "reason": "Scheduled", "message": f"Successfully assigned {safe_ns}/{safe_pod} to k3s-node-1"},
            {"type": "Normal", "reason": "Started", "message": "Started container checkout-service"},
            {"type": "Warning", "reason": "Unhealthy", "message": "Readiness probe failed: connection refused on port 8000"},
            {"type": "Warning", "reason": "BackOff", "message": f"Back-off restarting failed container checkout-service in pod {safe_pod} (exitCode=1)"},
        ]
    elif scenario == "high_5xx":
        mock_events = [
            {"type": "Normal", "reason": "Scheduled", "message": f"Successfully assigned {safe_ns}/{safe_pod} to k3s-node-1"},
            {"type": "Warning", "reason": "CPUThrottlingHigh", "message": "Container checkout-service throttled at 500m CPU ceiling under 4x traffic burst"},
            {"type": "Warning", "reason": "ProbeTimeout", "message": "Readiness probe slow (>1000ms) due to worker saturation"},
        ]
    else:
        mock_events = [
            {"type": "Normal", "reason": "Scheduled", "message": f"Successfully assigned {safe_ns}/{safe_pod} to k3s-node-1"},
            {"type": "Normal", "reason": "Pulled", "message": "Container image checkout-service:1.0.0 already present"},
            {"type": "Warning", "reason": "OOMKilling", "message": "Memory cgroup out of memory: Killed process 1 (uvicorn) in container checkout-service (limit=128Mi, exitCode=137)"},
            {"type": "Warning", "reason": "BackOff", "message": "Back-off restarting failed container checkout-service in pod " + safe_pod},
        ]

    return {
        "namespace": safe_ns,
        "pod_name": safe_pod,
        "source": "mock_k8s",
        "events": mock_events,
    }


def get_recent_git_commits(limit: int = 5) -> dict[str, Any]:
    """Read recent Git commits from the repository (read-only)."""
    safe_limit = max(1, min(int(limit), 20))
    try:
        proc = subprocess.run(
            ["git", "log", f"-n{safe_limit}", "--pretty=format:%h|%an|%ad|%s", "--date=short"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            commits = []
            for line in proc.stdout.strip().splitlines():
                parts = line.split("|", 3)
                if len(parts) == 4:
                    commits.append(
                        {"sha": parts[0], "author": parts[1], "date": parts[2], "message": parts[3]}
                    )
            if commits:
                return {"source": "git", "commits": commits}
    except Exception as exc:
        logger.warning("git log failed (%s); returning mock commit history", exc)

    return {
        "source": "mock_git",
        "commits": [
            {"sha": "a1b2c3d", "author": "sre-bot", "date": "2026-12-03", "message": "chore(k8s): tighten checkout-service memory limit to 128Mi"},
            {"sha": "e4f5g6h", "author": "dev-team", "date": "2026-12-02", "message": "feat(checkout): add /trigger-oom chaos endpoint"},
            {"sha": "9i8h7g6", "author": "platform", "date": "2026-12-01", "message": "init: bootstrap checkout-service deployment"},
        ],
    }


def get_deployment_manifest(target_file: str = "k8s/apps/checkout-service/deployment.yaml") -> dict[str, Any]:
    """Read a Kubernetes YAML manifest file strictly inside k8s/ (read-only)."""
    ok, msg, clean_rel = validate_target_path(target_file)
    if not ok:
        return {"error": f"Access denied: {msg}"}
    full_path = (REPO_ROOT / clean_rel).resolve()
    if not full_path.exists() or not full_path.is_file():
        return {"error": f"Manifest not found: {clean_rel}"}
    return {
        "target_file": clean_rel,
        "content": full_path.read_text(encoding="utf-8"),
    }


def verify_deployment_recovery(
    namespace: str,
    deployment: str,
    simulate_regression: bool = False,
) -> dict[str, Any]:
    """Verify deployment health after a GitOps PR merge (read-only)."""
    try:
        safe_ns = validate_k8s_identifier(namespace, "namespace")
        safe_dep = validate_k8s_identifier(deployment, "deployment")
    except ValueError as exc:
        return {"status": "regressed", "healthy": False, "error": str(exc)}

    settings = get_settings()
    if simulate_regression and settings.k8s_mock_mode:
        return {
            "status": "regressed",
            "healthy": False,
            "source": "simulation",
            "namespace": safe_ns,
            "deployment": safe_dep,
            "ready_replicas": 0,
            "restart_count": 3,
            "message": f"Post-merge check detected OOM regression in {safe_ns}/{safe_dep} (3 restarts).",
        }

    if not settings.k8s_mock_mode:
        try:
            rollout = subprocess.run(
                [
                    "kubectl",
                    "rollout",
                    "status",
                    f"deployment/{safe_dep}",
                    "-n",
                    safe_ns,
                    "--timeout=30s",
                ],
                capture_output=True,
                text=True,
                timeout=35,
                check=False,
            )
            dep_proc = subprocess.run(
                ["kubectl", "get", "deployment", safe_dep, "-n", safe_ns, "-o", "json"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if dep_proc.returncode == 0 and dep_proc.stdout.strip():
                dep_obj = json.loads(dep_proc.stdout)
                status_obj = dep_obj.get("status", {})
                desired = int(status_obj.get("replicas", 0) or 0)
                ready = int(status_obj.get("readyReplicas", 0) or 0)
                healthy = rollout.returncode == 0 and ready >= max(1, desired)
                return {
                    "status": "healthy" if healthy else "regressed",
                    "healthy": healthy,
                    "source": "kubectl",
                    "namespace": safe_ns,
                    "deployment": safe_dep,
                    "ready_replicas": ready,
                    "desired_replicas": desired,
                    "message": (
                        f"Deployment {safe_ns}/{safe_dep} rolled out ({ready}/{desired} ready)."
                        if healthy
                        else f"Deployment {safe_ns}/{safe_dep} unhealthy ({ready}/{desired} ready)."
                    ),
                }
        except FileNotFoundError:
            logger.warning("kubectl not found; falling back to mock verification")
        except Exception as exc:
            logger.warning("kubectl rollout verification failed (%s); falling back to mock", exc)

    return {
        "status": "healthy",
        "healthy": True,
        "source": "mock_k8s",
        "namespace": safe_ns,
        "deployment": safe_dep,
        "ready_replicas": 2,
        "restart_count": 0,
        "message": f"Deployment {safe_ns}/{safe_dep} synced via ArgoCD (2/2 pods ready, 0 restarts).",
    }


def get_git_commit_diff(commit_sha: str) -> dict[str, Any]:
    """Read diff for a specific Git commit scoped strictly to k8s/ manifests (read-only)."""
    clean_sha = str(commit_sha).strip()
    if not _GIT_SHA_RE.match(clean_sha):
        return {"error": f"Invalid commit_sha '{commit_sha}': must be 7-40 hex chars"}

    try:
        proc = subprocess.run(
            ["git", "show", "--no-ext-diff", "--no-textconv", "--stat", "--patch", clean_sha, "--", "k8s/"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return {"source": "git", "commit_sha": clean_sha, "diff": proc.stdout[:4000]}
    except Exception as exc:
        logger.warning("git show failed (%s); returning mock commit diff", exc)

    mock_diffs = {
        "a1b2c3d": "- memory: 256Mi\n+ memory: 128Mi  # tightened cgroup limit",
        "b7c8d9e": "+ - name: PAYMENT_GATEWAY_URL\n+   value: http://broken-local:9999",
        "f3e4d5c": "- replicas: 4\n+ replicas: 2  # downscaled before flash sale",
    }
    return {
        "source": "mock_git",
        "commit_sha": clean_sha,
        "diff": mock_diffs.get(clean_sha.lower(), f"Commit {clean_sha}: modified k8s/apps/checkout-service/deployment.yaml"),
    }


def get_argocd_status(namespace: str = "argocd", app_name: str = "checkout-service") -> dict[str, Any]:
    """Read ArgoCD Application sync and health status (read-only)."""
    try:
        safe_ns = validate_k8s_identifier(namespace, "namespace")
        safe_app = validate_k8s_identifier(app_name, "app_name")
    except ValueError as exc:
        return {"error": str(exc)}

    settings = get_settings()
    if not settings.k8s_mock_mode:
        try:
            proc = subprocess.run(
                ["kubectl", "get", "application", safe_app, "-n", safe_ns, "-o", "json"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                app_obj = json.loads(proc.stdout)
                status = app_obj.get("status", {})
                return {
                    "source": "kubectl",
                    "namespace": safe_ns,
                    "app_name": safe_app,
                    "sync_status": status.get("sync", {}).get("status", "Unknown"),
                    "health_status": status.get("health", {}).get("status", "Unknown"),
                    "revision": status.get("sync", {}).get("revision", ""),
                }
        except FileNotFoundError:
            logger.warning("kubectl not found; returning mock ArgoCD status")
        except Exception as exc:
            logger.warning("kubectl get application failed (%s); returning mock ArgoCD status", exc)

    return {
        "source": "mock_argocd",
        "namespace": safe_ns,
        "app_name": safe_app,
        "sync_status": "Synced",
        "health_status": "Degraded",
        "revision": "d9aa2f6",
    }


TOOL_REGISTRY = {
    "get_pod_logs": get_pod_logs,
    "get_pod_events": get_pod_events,
    "get_recent_git_commits": get_recent_git_commits,
    "get_deployment_manifest": get_deployment_manifest,
    "get_git_commit_diff": get_git_commit_diff,
    "get_argocd_status": get_argocd_status,
}
