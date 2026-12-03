"""End-to-end tests for the GitOps Self-Healing Cluster Assistant Phase 1."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient

from agent.gitops import validate_yaml_patch
from agent.main import app
from agent.orchestrator import GitOpsOrchestrator
from agent.schemas import RemediationPlan, TriageResult
from agent.vision import generate_mock_grafana_png

REPO_ROOT = Path(__file__).resolve().parent.parent


class FakeInteractionsResource:
    """Simulates google-genai client.interactions.create across all 4 steps."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self._turn = 0

    def create(self, **kwargs):
        self.calls.append(kwargs)
        self._turn += 1
        model = kwargs.get("model")
        has_response_format = "response_format" in kwargs
        prev_id = kwargs.get("previous_interaction_id")

        # Step 1: Triage (gemini-3.5-flash-lite)
        if model == "gemini-3.5-flash-lite" and has_response_format:
            input_text = str(kwargs.get("input", ""))
            if "PodOOMKilled" in input_text:
                payload = TriageResult(
                    should_escalate=True,
                    priority="P1",
                    category="OOMKilled",
                    reason="Container exited with code 137 due to cgroup memory exhaustion.",
                )
            else:
                payload = TriageResult(
                    should_escalate=False,
                    priority="IGNORE",
                    category="TransientWarning",
                    reason="Non-actionable transient probe jitter.",
                )
            return SimpleNamespace(
                id="int-triage-001",
                status="completed",
                output_text=payload.model_dump_json(),
                steps=[],
            )

        # Step 2a: Multimodal Investigation initial turn -> requests tool calls
        if model == "gemini-4-hydrogen" and not has_response_format and prev_id is None:
            return SimpleNamespace(
                id="int-investigate-001",
                status="requires_action",
                output_text="",
                steps=[
                    SimpleNamespace(
                        type="thought",
                        summary=[
                            SimpleNamespace(
                                text="Grafana PNG shows a classic sawtooth memory spike hitting the 128Mi limit three times. "
                                "Inspecting pod logs, events, git history, and deployment manifest."
                            )
                        ],
                    ),
                    SimpleNamespace(
                        type="function_call",
                        id="call_logs_1",
                        name="get_pod_logs",
                        arguments={"namespace": "production", "pod_name": "checkout-service-7d9f-abc", "tail_lines": 50},
                    ),
                    SimpleNamespace(
                        type="function_call",
                        id="call_events_1",
                        name="get_pod_events",
                        arguments={"namespace": "production", "pod_name": "checkout-service-7d9f-abc"},
                    ),
                    SimpleNamespace(
                        type="function_call",
                        id="call_manifest_1",
                        name="get_deployment_manifest",
                        arguments={"target_file": "k8s/apps/checkout-service/deployment.yaml"},
                    ),
                ],
            )

        # Step 2b: Multimodal Investigation after tool results
        if model == "gemini-4-hydrogen" and not has_response_format and prev_id == "int-investigate-001":
            return SimpleNamespace(
                id="int-investigate-002",
                status="completed",
                output_text=(
                    "Root cause confirmed: checkout-service hit its 128Mi memory limit (exit code 137 / OOMKilled) "
                    "during memory allocation spikes, as seen in the Grafana sawtooth chart and kernel cgroup logs."
                ),
                steps=[
                    SimpleNamespace(
                        type="thought",
                        summary=[
                            SimpleNamespace(
                                text="Logs confirm anon-rss reached 130944kB against a 131072kB (128Mi) limit. "
                                "Raising memory limit to 512Mi and request to 256Mi in deployment.yaml."
                            )
                        ],
                    )
                ],
            )

        # Step 3: Structured Remediation (gemini-4-hydrogen with previous_interaction_id + schema)
        if model == "gemini-4-hydrogen" and has_response_format and prev_id == "int-investigate-002":
            manifest_path = REPO_ROOT / "k8s" / "apps" / "checkout-service" / "deployment.yaml"
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            manifest["spec"]["template"]["spec"]["containers"][0]["resources"] = {
                "requests": {"cpu": "100m", "memory": "256Mi"},
                "limits": {"cpu": "500m", "memory": "512Mi"},
            }
            patched_yaml = yaml.safe_dump(manifest, sort_keys=False)

            plan = RemediationPlan(
                root_cause="checkout-service container exceeded its 128Mi cgroup memory limit (OOMKilled exit code 137).",
                confidence_score=0.96,
                action_type="update_memory_limit",
                target_file="k8s/apps/checkout-service/deployment.yaml",
                yaml_patch=patched_yaml,
                risk_level="low",
                rollback_commit_sha="a1b2c3d",
            )
            return SimpleNamespace(
                id="int-remediate-003",
                status="completed",
                output_text=plan.model_dump_json(),
                steps=[
                    SimpleNamespace(
                        type="thought",
                        summary=[SimpleNamespace(text="Generated validated 512Mi memory limit YAML patch.")],
                    )
                ],
            )

        raise AssertionError(f"Unexpected interactions.create call: {kwargs}")


class FakeGenAIClient:
    """Minimal fake google.genai.Client."""

    def __init__(self) -> None:
        self.interactions = FakeInteractionsResource()


def test_end_to_end_oom_pipeline():
    """Send mock PodOOMKilled alert + memory-spike PNG and verify full 4-step output."""
    fake_client = FakeGenAIClient()
    png_bytes = generate_mock_grafana_png()
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    png_b64 = base64.b64encode(png_bytes).decode("utf-8")

    payload = {
        "incident_id": "INC-2026-001",
        "namespace": "production",
        "pod_name": "checkout-service-7d9f-abc",
        "deployment": "checkout-service",
        "alert_name": "PodOOMKilled",
        "severity": "critical",
        "timestamp": "2026-12-03T10:44:05Z",
        "grafana_snapshot_b64": png_b64,
    }

    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=fake_client)):
        client = TestClient(app)
        resp = client.post("/api/v1/alerts", json=payload)

    assert resp.status_code == 200, resp.text
    data = resp.json()
    print("\n--- End-to-End Pipeline JSON Output ---")
    print(json.dumps(data, indent=2))

    assert data["incident_id"] == "INC-2026-001"
    assert data["status"] == "dry_run_validated"
    assert data["triage"]["should_escalate"] is True
    assert data["triage"]["priority"] == "P1"
    assert len(data["thinking_summaries"]) == 3
    assert len(data["tool_calls"]) == 3
    assert {tc["tool_name"] for tc in data["tool_calls"]} == {
        "get_pod_logs",
        "get_pod_events",
        "get_deployment_manifest",
    }
    assert data["remediation"]["action_type"] == "update_memory_limit"
    assert data["remediation"]["confidence_score"] >= 0.9
    assert "512Mi" in data["remediation"]["yaml_patch"]
    assert data["pr_url"].startswith("https://github.com/")
    assert data["telemetry"]["triage_model"] == "gemini-3.5-flash-lite"
    assert data["telemetry"]["reasoning_model"] == "gemini-4-hydrogen"

    # Verify multimodal image input was sent to gemini-4-hydrogen
    investigate_call = fake_client.interactions.calls[1]
    assert investigate_call["generation_config"] == {
        "thinking_level": "high",
        "thinking_summaries": "auto",
    }
    assert investigate_call["input"][1]["type"] == "image"
    assert investigate_call["input"][1]["mime_type"] == "image/png"


def test_noise_alert_ignored():
    """Verify non-escalated alerts stop cleanly after Step 1 triage."""
    fake_client = FakeGenAIClient()
    payload = {
        "incident_id": "INC-2026-002",
        "namespace": "staging",
        "pod_name": "checkout-service-dev-123",
        "deployment": "checkout-service",
        "alert_name": "ProbeLatencyJitter",
        "severity": "info",
        "timestamp": "2026-12-03T10:45:00Z",
    }

    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=fake_client)):
        client = TestClient(app)
        resp = client.post("/api/v1/alerts", json=payload)

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ignored"
    assert data["triage"]["should_escalate"] is False
    assert data["remediation"] is None
    assert len(fake_client.interactions.calls) == 1


def test_gitops_yaml_safety_guard():
    """Verify path traversal and invalid YAML are rejected before any PR."""
    ok, msg = validate_yaml_patch("apiVersion: apps/v1\nkind: Deployment\n", "../secrets.yaml")
    assert not ok
    assert "Unsafe target_file" in msg

    ok2, msg2 = validate_yaml_patch("not: [valid: yaml", "k8s/apps/checkout-service/deployment.yaml")
    assert not ok2
    assert "Invalid YAML" in msg2


def test_checkout_service_health():
    """Verify target checkout-service /health endpoint responds cleanly."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "checkout_main", REPO_ROOT / "apps" / "checkout-service" / "main.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    client = TestClient(mod.app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "healthy"


def test_sse_event_bus_and_simulate_approve_endpoints():
    """Verify SSE event_bus, /api/v1/simulate-oom, and /api/v1/incidents/{id}/approve."""
    import asyncio
    from agent.demo_client import DemoGenAIClient
    from agent.events import event_bus

    # 1. Verify EventBus pub/sub
    async def _check_bus():
        q = event_bus.subscribe()
        await event_bus.publish("triage_complete", "INC-TEST-SSE", {"priority": "P1"})
        msg = await asyncio.wait_for(q.get(), timeout=1.0)
        event_bus.unsubscribe(q)
        parsed = json.loads(msg)
        assert parsed["type"] == "triage_complete"
        assert parsed["incident_id"] == "INC-TEST-SSE"

    asyncio.run(_check_bus())

    # 2. Verify /api/v1/simulate-oom and /api/v1/incidents/{id}/approve
    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=DemoGenAIClient())):
        client = TestClient(app)
        sim_resp = client.post("/api/v1/simulate-oom")
        assert sim_resp.status_code == 200
        sim_data = sim_resp.json()
        assert sim_data["status"] == "queued"
        incident_id = sim_data["incident_id"]
        assert incident_id.startswith("INC-OOM-")

        # BackgroundTasks runs synchronously inside TestClient; verify incident recorded
        inc_resp = client.get("/api/v1/incidents")
        assert inc_resp.status_code == 200
        incidents = inc_resp.json()
        assert any(i["incident_id"] == incident_id for i in incidents)

        # Approve & Merge PR
        approve_resp = client.post(f"/api/v1/incidents/{incident_id}/approve")
        assert approve_resp.status_code == 200
        approve_data = approve_resp.json()
        assert approve_data["success"] is True
        assert approve_data["merged"] is True
        assert approve_data["incident_id"] == incident_id


def test_503_fallback_and_unified_diff_and_pipeline_error():
    """Verify sticky 503 fallback, 5m cooldown, parallel tool batching, unified_diff, and pipeline_error SSE."""
    import asyncio
    from agent.events import event_bus
    from agent.main import _run_pipeline_task
    from agent.orchestrator import _compute_unified_diff
    from agent.schemas import AlertPayload

    GitOpsOrchestrator.reset_cooldown()

    # 1. Unified diff check
    before = "resources:\n  limits:\n    memory: 128Mi\n"
    after = "resources:\n  limits:\n    memory: 512Mi\n"
    udiff = _compute_unified_diff(before, after, "k8s/apps/checkout-service/deployment.yaml")
    assert "-    memory: 128Mi" in udiff
    assert "+    memory: 512Mi" in udiff

    # 2. Sticky 503 fallback + parallel tool batching + 5-minute cooldown check
    class FlakyInteractions(FakeInteractionsResource):
        def __init__(self) -> None:
            super().__init__()
            self.hydrogen_attempts = 0
            self.tool_result_batches: list[int] = []

        def create(self, **kwargs):
            model = kwargs.get("model")
            prev_id = kwargs.get("previous_interaction_id")
            if model == "gemini-4-hydrogen":
                self.hydrogen_attempts += 1
                raise RuntimeError("503 SERVICE_UNAVAILABLE: high demand")

            if model == "gemini-3.5-flash-lite":
                if "response_format" in kwargs and "RemediationPlan" in str(kwargs["response_format"]):
                    kwargs_copy = dict(kwargs, model="gemini-4-hydrogen", previous_interaction_id="int-investigate-002")
                    return super().create(**kwargs_copy)
                if "response_format" not in kwargs and prev_id is None:
                    # Initial investigation turn on fallback model requests 3 tools in parallel
                    kwargs_copy = dict(kwargs, model="gemini-4-hydrogen")
                    return super().create(**kwargs_copy)
                if "response_format" not in kwargs and prev_id is not None:
                    # Record that all 3 tool results arrived in a single parallel batch
                    self.tool_result_batches.append(len(kwargs.get("input", [])))
                    return SimpleNamespace(
                        id="int-fallback-002",
                        status="completed",
                        output_text="Fallback investigation complete.",
                        steps=[],
                    )
            return super().create(**kwargs)

    flaky_interactions = FlakyInteractions()
    flaky_client = SimpleNamespace(interactions=flaky_interactions)
    alert = AlertPayload(
        incident_id="INC-503-TEST",
        namespace="production",
        pod_name="checkout-service-abc",
        deployment="checkout-service",
        alert_name="PodOOMKilled",
        severity="critical",
        timestamp="2026-12-03T18:00:00Z",
    )
    result = GitOpsOrchestrator(client=flaky_client).run(alert)
    assert result.telemetry["reasoning_model"] == "gemini-3.5-flash-lite"
    assert result.remediation is not None
    # Sticky fallback: gemini-4-hydrogen attempted only ONCE for the entire incident
    assert flaky_interactions.hydrogen_attempts == 1
    # Parallel tool execution: all 3 tool results sent back in a single batch
    assert flaky_interactions.tool_result_batches == [3]
    assert GitOpsOrchestrator.is_in_cooldown() is True

    # Incident 2 during 5-minute cooldown: 0 attempts to gemini-4-hydrogen
    flaky_interactions.hydrogen_attempts = 0
    result2 = GitOpsOrchestrator(client=flaky_client).run(alert)
    assert result2.telemetry["reasoning_model"] == "gemini-3.5-flash-lite"
    assert flaky_interactions.hydrogen_attempts == 0

    GitOpsOrchestrator.reset_cooldown()

    # 3. pipeline_error SSE check
    async def _check_error_sse():
        q = event_bus.subscribe()
        with patch("agent.main.get_orchestrator", side_effect=RuntimeError("Simulated API failure")):
            _run_pipeline_task(alert)
        msg = await asyncio.wait_for(q.get(), timeout=1.0)
        event_bus.unsubscribe(q)
        parsed = json.loads(msg)
        assert parsed["type"] == "pipeline_error"
        assert "Simulated API failure" in parsed["data"]["error"]

    asyncio.run(_check_error_sse())


