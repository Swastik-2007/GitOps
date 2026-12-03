"""Deterministic demo Gemini Interactions API client for zero-key local testing."""

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

from agent.schemas import RemediationPlan, TriageResult

REPO_ROOT = Path(__file__).resolve().parent.parent


class _DemoInteractions:
    """Simulates google-genai client.interactions.create with realistic streaming delays."""

    def create(self, **kwargs: Any) -> SimpleNamespace:
        model = kwargs.get("model", "")
        has_response_format = "response_format" in kwargs
        prev_id = kwargs.get("previous_interaction_id")

        if model == "gemini-3.5-flash-lite" and has_response_format:
            time.sleep(0.35)
            verdict = TriageResult(
                should_escalate=True,
                priority="P1",
                category="OOMKilled",
                reason="Container checkout-service terminated with exit code 137 (cgroup OOM).",
            )
            return SimpleNamespace(
                id="demo-int-triage-001",
                status="completed",
                output_text=verdict.model_dump_json(),
                steps=[],
            )

        if model == "gemini-4-hydrogen" and not has_response_format and prev_id is None:
            time.sleep(0.5)
            return SimpleNamespace(
                id="demo-int-investigate-001",
                status="requires_action",
                output_text="",
                steps=[
                    SimpleNamespace(
                        type="thought",
                        summary=[
                            SimpleNamespace(
                                text="Inspecting Grafana memory snapshot: clear sawtooth pattern climbing from ~24Mi to the 128Mi cgroup limit three times, followed by sharp drops from OOMKilled container restarts."
                            )
                        ],
                    ),
                    SimpleNamespace(
                        type="function_call",
                        id="demo_call_logs",
                        name="get_pod_logs",
                        arguments={
                            "namespace": "production",
                            "pod_name": "checkout-service-7d9f-abc",
                            "tail_lines": 50,
                        },
                    ),
                    SimpleNamespace(
                        type="function_call",
                        id="demo_call_events",
                        name="get_pod_events",
                        arguments={
                            "namespace": "production",
                            "pod_name": "checkout-service-7d9f-abc",
                        },
                    ),
                    SimpleNamespace(
                        type="function_call",
                        id="demo_call_commits",
                        name="get_recent_git_commits",
                        arguments={"limit": 5},
                    ),
                    SimpleNamespace(
                        type="function_call",
                        id="demo_call_manifest",
                        name="get_deployment_manifest",
                        arguments={"target_file": "k8s/apps/checkout-service/deployment.yaml"},
                    ),
                ],
            )

        if model == "gemini-4-hydrogen" and not has_response_format and prev_id == "demo-int-investigate-001":
            time.sleep(0.6)
            return SimpleNamespace(
                id="demo-int-investigate-002",
                status="completed",
                output_text=(
                    "checkout-service is repeatedly OOMKilled (exit code 137) because its container "
                    "memory limit is capped at 128Mi while burst allocations reach ~130Mi."
                ),
                steps=[
                    SimpleNamespace(
                        type="thought",
                        summary=[
                            SimpleNamespace(
                                text="Correlated kernel cgroup OOMKilling events (anon-rss=130944kB / limit=131072kB) with commit a1b2c3d which tightened memory limit to 128Mi. Increasing limit to 512Mi and request to 256Mi resolves the crash loop."
                            )
                        ],
                    )
                ],
            )

        if model == "gemini-4-hydrogen" and has_response_format and prev_id == "demo-int-investigate-002":
            time.sleep(0.45)
            manifest_path = REPO_ROOT / "k8s" / "apps" / "checkout-service" / "deployment.yaml"
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            manifest["spec"]["template"]["spec"]["containers"][0]["resources"] = {
                "requests": {"cpu": "100m", "memory": "256Mi"},
                "limits": {"cpu": "500m", "memory": "512Mi"},
            }
            patched_yaml = yaml.safe_dump(manifest, sort_keys=False)

            plan = RemediationPlan(
                root_cause=(
                    "checkout-service container exceeded its 128Mi cgroup memory limit "
                    "(OOMKilled exit code 137) during burst allocation."
                ),
                confidence_score=0.96,
                action_type="update_memory_limit",
                target_file="k8s/apps/checkout-service/deployment.yaml",
                yaml_patch=patched_yaml,
                risk_level="low",
                rollback_commit_sha="a1b2c3d",
            )
            return SimpleNamespace(
                id="demo-int-remediate-003",
                status="completed",
                output_text=plan.model_dump_json(),
                steps=[
                    SimpleNamespace(
                        type="thought",
                        summary=[
                            SimpleNamespace(
                                text="Validated Kubernetes Deployment YAML patch raising memory limit from 128Mi to 512Mi."
                            )
                        ],
                    )
                ],
            )

        raise RuntimeError(f"Unexpected demo interaction call: {kwargs}")


class DemoGenAIClient:
    """Drop-in replacement for genai.Client when GEMINI_API_KEY is not configured."""

    def __init__(self) -> None:
        self.interactions = _DemoInteractions()
