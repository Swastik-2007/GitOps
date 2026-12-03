"""Read-only SRE investigation tools for Gemini Function Calling.

Strictly read-only: never executes `kubectl apply` or `kubectl patch`.
"""

import logging
import subprocess
from pathlib import Path
from typing import Any

from agent.config import get_settings

logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent


def get_pod_logs(namespace: str, pod_name: str, tail_lines: int = 50) -> dict[str, Any]:
    """Fetch recent container logs for a Kubernetes pod (read-only)."""
    settings = get_settings()
    if not settings.k8s_mock_mode:
        try:
            proc = subprocess.run(
                ["kubectl", "logs", pod_name, "-n", namespace, f"--tail={tail_lines}", "--previous"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return {"namespace": namespace, "pod_name": pod_name, "source": "kubectl", "logs": proc.stdout}
        except FileNotFoundError:
            logger.warning("kubectl not found; falling back to mock pod logs")
        except Exception as exc:
            logger.warning("kubectl logs failed (%s); falling back to mock logs", exc)

    mock_logs = (
        f"2026-12-03T10:41:02Z INFO  checkout-service: Starting uvicorn on 0.0.0.0:8000\n"
        f"2026-12-03T10:42:15Z INFO  checkout-service: GET /health -> 200 OK (allocated_mb=18.4)\n"
        f"2026-12-03T10:44:01Z WARN  checkout-service: OOM simulation triggered: allocating 32MB chunks\n"
        f"2026-12-03T10:44:01Z INFO  checkout-service: Allocated chunk 1 (32 MB total)\n"
        f"2026-12-03T10:44:02Z INFO  checkout-service: Allocated chunk 2 (64 MB total)\n"
        f"2026-12-03T10:44:02Z INFO  checkout-service: Allocated chunk 3 (96 MB total)\n"
        f"2026-12-03T10:44:03Z ERROR kernel: Memory cgroup out of memory: Killed process 1 (uvicorn) "
        f"total-vm:248120kB, anon-rss:130944kB, limit:131072kB (128Mi) -> Exit Code 137 (OOMKilled)\n"
    )
    return {
        "namespace": namespace,
        "pod_name": pod_name,
        "source": "mock_k8s",
        "logs": mock_logs,
    }


def get_pod_events(namespace: str, pod_name: str) -> dict[str, Any]:
    """Fetch Kubernetes Warning/Normal events for a pod (read-only)."""
    settings = get_settings()
    if not settings.k8s_mock_mode:
        try:
            proc = subprocess.run(
                [
                    "kubectl",
                    "get",
                    "events",
                    "-n",
                    namespace,
                    "--field-selector",
                    f"involvedObject.name={pod_name}",
                    "-o",
                    "json",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return {"namespace": namespace, "pod_name": pod_name, "source": "kubectl", "events": proc.stdout}
        except FileNotFoundError:
            logger.warning("kubectl not found; falling back to mock pod events")
        except Exception as exc:
            logger.warning("kubectl get events failed (%s); falling back to mock events", exc)

    return {
        "namespace": namespace,
        "pod_name": pod_name,
        "source": "mock_k8s",
        "events": [
            {"type": "Normal", "reason": "Scheduled", "message": f"Successfully assigned {namespace}/{pod_name} to k3s-node-1"},
            {"type": "Normal", "reason": "Pulled", "message": "Container image checkout-service:1.0.0 already present"},
            {"type": "Warning", "reason": "OOMKilling", "message": "Memory cgroup out of memory: Killed process 1 (uvicorn) in container checkout-service (limit=128Mi, exitCode=137)"},
            {"type": "Warning", "reason": "BackOff", "message": "Back-off restarting failed container checkout-service in pod " + pod_name},
        ],
    }


def get_recent_git_commits(limit: int = 5) -> dict[str, Any]:
    """Read recent Git commits from the repository (read-only)."""
    try:
        proc = subprocess.run(
            ["git", "log", f"-n{limit}", "--pretty=format:%h|%an|%ad|%s", "--date=short"],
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
    """Read a Kubernetes manifest file from the repository (read-only)."""
    clean_rel = target_file.lstrip("/").replace("\\", "/")
    full_path = (REPO_ROOT / clean_rel).resolve()
    if not str(full_path).startswith(str(REPO_ROOT.resolve())):
        return {"error": "Access denied: path outside repository root"}
    if not full_path.exists():
        return {"error": f"Manifest not found: {clean_rel}"}
    return {
        "target_file": clean_rel,
        "content": full_path.read_text(encoding="utf-8"),
    }


TOOL_REGISTRY = {
    "get_pod_logs": get_pod_logs,
    "get_pod_events": get_pod_events,
    "get_recent_git_commits": get_recent_git_commits,
    "get_deployment_manifest": get_deployment_manifest,
}
