"""Deterministic demo Gemini Interactions API client for zero-key local testing."""

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

from agent.schemas import RemediationPlan, TriageResult

REPO_ROOT = Path(__file__).resolve().parent.parent


def _detect_scenario(text: str) -> str:
    lowered = text.lower()
    if "crashloop" in lowered:
        return "crashloop"
    if "5xx" in lowered or "higherrorrate" in lowered or "cpu" in lowered:
        return "high_5xx"
    return "oom"


class _DemoInteractions:
    """Simulates google-genai client.interactions.create across OOM, CrashLoop, 5xx & Chat."""

    def create(self, **kwargs: Any) -> SimpleNamespace:
        model = kwargs.get("model", "")
        has_response_format = "response_format" in kwargs
        prev_id = kwargs.get("previous_interaction_id")
        raw_input = str(kwargs.get("input", ""))

        if model == "gemini-3.5-flash-lite" and has_response_format:
            time.sleep(0.25)
            scenario = _detect_scenario(raw_input)
            if scenario == "crashloop":
                verdict = TriageResult(
                    should_escalate=True,
                    priority="P1",
                    category="CrashLoopBackOff",
                    reason="Container checkout-service failing startup health checks with exit code 1.",
                )
            elif scenario == "high_5xx":
                verdict = TriageResult(
                    should_escalate=True,
                    priority="P1",
                    category="HighErrorRate5xx",
                    reason="CPU throttling (98%) causing 18.4% HTTP 503 responses across 2 replicas.",
                )
            else:
                verdict = TriageResult(
                    should_escalate=True,
                    priority="P1",
                    category="OOMKilled",
                    reason="Container checkout-service terminated with exit code 137 (cgroup OOM).",
                )
            return SimpleNamespace(
                id=f"demo-int-triage-{scenario}-001",
                status="completed",
                output_text=verdict.model_dump_json(),
                steps=[],
            )

        if model == "gemini-4-hydrogen" and not has_response_format and prev_id is None:
            time.sleep(0.35)
            scenario = _detect_scenario(raw_input)
            if scenario == "crashloop":
                pod_name = "checkout-service-crashloop-91a"
                thought = (
                    "Grafana restart chart shows exponential CrashLoopBackOff restarts after recent rollout. "
                    "Inspecting pod logs, events, ArgoCD status, git diff, and deployment manifest."
                )
                extra_call = SimpleNamespace(
                    type="function_call",
                    id="demo_call_diff",
                    name="get_git_commit_diff",
                    arguments={"commit_sha": "b7c8d9e"},
                )
            elif scenario == "high_5xx":
                pod_name = "checkout-service-5xx-44b"
                thought = (
                    "Grafana CPU & 5xx chart shows sustained 98% CPU saturation and 18.4% HTTP 503s. "
                    "Checking pod logs, events, ArgoCD status, and replica count in deployment.yaml."
                )
                extra_call = SimpleNamespace(
                    type="function_call",
                    id="demo_call_argo",
                    name="get_argocd_status",
                    arguments={"namespace": "argocd", "app_name": "checkout-service"},
                )
            else:
                pod_name = "checkout-service-7d9f-abc"
                thought = (
                    "Inspecting Grafana memory snapshot: clear sawtooth pattern climbing from ~24Mi to the "
                    "128Mi cgroup limit three times, followed by sharp drops from OOMKilled container restarts."
                )
                extra_call = SimpleNamespace(
                    type="function_call",
                    id="demo_call_commits",
                    name="get_recent_git_commits",
                    arguments={"limit": 5},
                )

            return SimpleNamespace(
                id=f"demo-int-investigate-{scenario}-001",
                status="requires_action",
                output_text="",
                steps=[
                    SimpleNamespace(type="thought", summary=[SimpleNamespace(text=thought)]),
                    SimpleNamespace(
                        type="function_call",
                        id="demo_call_logs",
                        name="get_pod_logs",
                        arguments={"namespace": "production", "pod_name": pod_name, "tail_lines": 50},
                    ),
                    SimpleNamespace(
                        type="function_call",
                        id="demo_call_events",
                        name="get_pod_events",
                        arguments={"namespace": "production", "pod_name": pod_name},
                    ),
                    extra_call,
                    SimpleNamespace(
                        type="function_call",
                        id="demo_call_manifest",
                        name="get_deployment_manifest",
                        arguments={"target_file": "k8s/apps/checkout-service/deployment.yaml"},
                    ),
                ],
            )

        if (
            model == "gemini-4-hydrogen"
            and not has_response_format
            and isinstance(prev_id, str)
            and prev_id.startswith("demo-int-investigate-")
        ):
            time.sleep(0.4)
            scenario = "crashloop" if "crashloop" in prev_id else ("high_5xx" if "high_5xx" in prev_id else "oom")
            if scenario == "crashloop":
                out = (
                    "checkout-service is in CrashLoopBackOff (exit code 1) due to invalid "
                    "PAYMENT_GATEWAY_URL introduced in commit b7c8d9e."
                )
                thought = (
                    "Logs show ConfigurationValidationError on PAYMENT_GATEWAY_URL='http://broken-local:9999'. "
                    "Rolling back deployment configuration restores healthy startup."
                )
            elif scenario == "high_5xx":
                out = (
                    "checkout-service is saturating CPU at 98% across 2 replicas, causing 18.4% HTTP 503 errors."
                )
                thought = (
                    "CPUThrottlingHigh events and 412 queued requests confirm under-provisioning. "
                    "Scaling replicas from 2 to 4 restores headroom cleanly."
                )
            else:
                out = (
                    "checkout-service is repeatedly OOMKilled (exit code 137) because its container "
                    "memory limit is capped at 128Mi while burst allocations reach ~130Mi."
                )
                thought = (
                    "Correlated kernel cgroup OOMKilling events (anon-rss=130944kB / limit=131072kB) with "
                    "commit a1b2c3d which tightened memory limit to 128Mi. Increasing limit to 512Mi and "
                    "request to 256Mi resolves the crash loop."
                )
            return SimpleNamespace(
                id=f"demo-int-investigated-{scenario}-002",
                status="completed",
                output_text=out,
                steps=[SimpleNamespace(type="thought", summary=[SimpleNamespace(text=thought)])],
            )

        if (
            model == "gemini-4-hydrogen"
            and has_response_format
            and isinstance(prev_id, str)
            and prev_id.startswith("demo-int-investigated-")
        ):
            time.sleep(0.35)
            scenario = "crashloop" if "crashloop" in prev_id else ("high_5xx" if "high_5xx" in prev_id else "oom")
            manifest_path = REPO_ROOT / "k8s" / "apps" / "checkout-service" / "deployment.yaml"
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))

            if scenario == "crashloop":
                manifest["spec"]["template"]["spec"]["containers"][0]["env"] = [
                    {"name": "APP_VERSION", "value": "1.0.0"},
                    {"name": "CONFIG_RELOAD_SAFE", "value": "true"},
                ]
                plan = RemediationPlan(
                    root_cause=(
                        "Broken PAYMENT_GATEWAY_URL config in commit b7c8d9e caused CrashLoopBackOff (exit code 1)."
                    ),
                    confidence_score=0.94,
                    action_type="rollback_deployment",
                    target_file="k8s/apps/checkout-service/deployment.yaml",
                    yaml_patch=yaml.safe_dump(manifest, sort_keys=False),
                    risk_level="low",
                    rollback_commit_sha="b7c8d9e",
                )
                thought = "Generated validated deployment rollback YAML removing broken startup configuration."
            elif scenario == "high_5xx":
                manifest["spec"]["replicas"] = 4
                plan = RemediationPlan(
                    root_cause=(
                        "2 replicas hit 98% CPU throttling under traffic spike, resulting in 18.4% HTTP 503 errors."
                    ),
                    confidence_score=0.92,
                    action_type="scale_replicas",
                    target_file="k8s/apps/checkout-service/deployment.yaml",
                    yaml_patch=yaml.safe_dump(manifest, sort_keys=False),
                    risk_level="low",
                    rollback_commit_sha="f3e4d5c",
                )
                thought = "Generated validated Horizontal scale-out patch increasing replicas from 2 to 4."
            else:
                manifest["spec"]["template"]["spec"]["containers"][0]["resources"] = {
                    "requests": {"cpu": "100m", "memory": "256Mi"},
                    "limits": {"cpu": "500m", "memory": "512Mi"},
                }
                plan = RemediationPlan(
                    root_cause=(
                        "checkout-service container exceeded its 128Mi cgroup memory limit "
                        "(OOMKilled exit code 137) during burst allocation."
                    ),
                    confidence_score=0.96,
                    action_type="update_memory_limit",
                    target_file="k8s/apps/checkout-service/deployment.yaml",
                    yaml_patch=yaml.safe_dump(manifest, sort_keys=False),
                    risk_level="low",
                    rollback_commit_sha="a1b2c3d",
                )
                thought = "Validated Kubernetes Deployment YAML patch raising memory limit from 128Mi to 512Mi."

            return SimpleNamespace(
                id=f"demo-int-remediate-{scenario}-003",
                status="completed",
                output_text=plan.model_dump_json(),
                steps=[SimpleNamespace(type="thought", summary=[SimpleNamespace(text=thought)])],
            )

        # Follow-up SRE Q&A turn (previous_interaction_id from remediate step)
        if not has_response_format and isinstance(prev_id, str) and (
            prev_id.startswith("demo-int-remediate-") or prev_id.startswith("demo-int-chat-")
        ):
            return SimpleNamespace(
                id="demo-int-chat-004",
                status="completed",
                output_text=(
                    "Based on the verified telemetry and Kubernetes policy guardrails: the proposed GitOps "
                    "patch keeps container privileges disabled, stays within blast-radius bounds "
                    "(<= 2048Mi memory, <= 4x scale, replicas in 1..20), and can be reverted in one click "
                    "via the rollback PR if post-merge checks detect any regression."
                ),
                steps=[],
            )

        raise RuntimeError(f"Unexpected demo interaction call: {kwargs}")


class DemoGenAIClient:
    """Drop-in replacement for genai.Client when GEMINI_API_KEY is not configured."""

    def __init__(self) -> None:
        self.interactions = _DemoInteractions()
