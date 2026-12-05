"""Functional and security tests for P2 Multi-Failure Scenarios, Tools, and SRE Chat."""

from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient

from agent.config import Settings
from agent.demo_client import DemoGenAIClient
from agent.main import app
from agent.orchestrator import GitOpsOrchestrator
from agent.tools import get_argocd_status, get_git_commit_diff
from agent.vision import fetch_grafana_snapshot


def test_crashloop_and_high_5xx_scenarios_end_to_end():
    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=DemoGenAIClient())):
        client = TestClient(app)

        # 1. CrashLoopBackOff scenario -> rollback_deployment + get_git_commit_diff
        r_crash = client.post("/api/v1/simulate?scenario=crashloop")
        assert r_crash.status_code == 200
        crash_id = r_crash.json()["incident_id"]
        assert crash_id.startswith("INC-CRASH-")

        inc_crash = client.get(f"/api/v1/incidents/{crash_id}").json()
        assert inc_crash["status"] == "dry_run_validated"
        assert inc_crash["triage"]["category"] == "CrashLoopBackOff"
        assert inc_crash["remediation"]["action_type"] == "rollback_deployment"
        assert inc_crash["policy_report"]["passed"] is True
        assert any(tc["tool_name"] == "get_git_commit_diff" for tc in inc_crash["tool_calls"])

        # 2. High 5xx / CPU Spike scenario -> scale_replicas (4) + get_argocd_status
        r_5xx = client.post("/api/v1/simulate?scenario=high_5xx")
        assert r_5xx.status_code == 200
        five_id = r_5xx.json()["incident_id"]
        assert five_id.startswith("INC-5XX-")

        inc_5xx = client.get(f"/api/v1/incidents/{five_id}").json()
        assert inc_5xx["status"] == "dry_run_validated"
        assert inc_5xx["triage"]["category"] == "HighErrorRate5xx"
        assert inc_5xx["remediation"]["action_type"] == "scale_replicas"
        assert inc_5xx["policy_report"]["passed"] is True
        patched = yaml.safe_load(inc_5xx["remediation"]["yaml_patch"])
        assert patched["spec"]["replicas"] == 4
        assert any(tc["tool_name"] == "get_argocd_status" for tc in inc_5xx["tool_calls"])

        # 3. Scenario Grafana PNG generators produce valid PNGs
        for scen in ("oom", "crashloop", "high_5xx"):
            png_bytes, source = fetch_grafana_snapshot("http://localhost:3000", "checkout-service", scenario=scen)
            assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
            assert scen in source or source == "mock_grafana_sawtooth"


def test_incident_followup_chat_and_p2_security_guards():
    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=DemoGenAIClient())):
        client = TestClient(app)
        sim = client.post("/api/v1/simulate?scenario=oom").json()
        inc_id = sim["incident_id"]

        # Valid follow-up chat
        chat_resp = client.post(
            f"/api/v1/incidents/{inc_id}/chat",
            json={"question": "Why is this patch safe and how do we revert it?"},
        )
        assert chat_resp.status_code == 200, chat_resp.text
        chat_data = chat_resp.json()
        assert chat_data["incident_id"] == inc_id
        assert "rollback" in chat_data["answer"].lower()

        # Invalid scenario rejected with 422
        assert client.post("/api/v1/simulate?scenario=evil_drop").status_code == 422

        # Empty, whitespace-only, null-byte, or oversized question rejected with 422
        assert client.post(f"/api/v1/incidents/{inc_id}/chat", json={"question": ""}).status_code == 422
        assert client.post(f"/api/v1/incidents/{inc_id}/chat", json={"question": "   "}).status_code == 422
        assert client.post(f"/api/v1/incidents/{inc_id}/chat", json={"question": "hi\x00there"}).status_code == 422
        assert client.post(f"/api/v1/incidents/{inc_id}/chat", json={"question": "x" * 1001}).status_code == 422

    # Invalid commit SHA / injection blocked in get_git_commit_diff
    for bad_sha in ("--exec=evil", "a1b2c3d; rm -rf /", "../.env", "short", "zzzzzzz"):
        res = get_git_commit_diff(bad_sha)
        assert "error" in res

    # Invalid namespace / app_name blocked in get_argocd_status
    assert "error" in get_argocd_status("--all-namespaces", "checkout-service")
    assert "error" in get_argocd_status("argocd", "app;id")

    # AGENT_API_KEY protects /simulate and /chat + error secret redaction
    api_protected = Settings(
        gemini_api_key="",
        github_token="",
        github_repo="Swastik-2007/GitOps",
        github_base_branch="main",
        grafana_url="http://localhost:3000",
        grafana_api_key="",
        dry_run=True,
        k8s_mock_mode=True,
        agent_api_key="p2-secret-key",
    )
    with patch("agent.main.get_settings", return_value=api_protected):
        assert client.post("/api/v1/simulate?scenario=crashloop").status_code == 401
        assert client.get("/api/v1/incidents").status_code == 401
        assert client.get(f"/api/v1/incidents/{inc_id}").status_code == 401
        assert client.post(
            f"/api/v1/incidents/{inc_id}/chat", json={"question": "status?"}
        ).status_code == 401

    # Secret redaction if LLM answer or error leaks token patterns
    with patch(
        "agent.orchestrator.GitOpsOrchestrator.ask_followup",
        return_value={
            "incident_id": inc_id,
            "model": "gemini-4-hydrogen",
            "interaction_id": "c1",
            "answer": "Token leaked: github_pat_SECRET123",
        },
    ):
        r_ans = client.post(f"/api/v1/incidents/{inc_id}/chat", json={"question": "test?"})
        assert r_ans.status_code == 200
        assert "github_pat_SECRET123" not in r_ans.json()["answer"]
        assert "***REDACTED***" in r_ans.json()["answer"]

    with patch("agent.orchestrator.GitOpsOrchestrator.ask_followup", side_effect=RuntimeError("Bearer tok123 AIzaSyFakeKey999")):
        r_err = client.post(f"/api/v1/incidents/{inc_id}/chat", json={"question": "test?"})
        assert r_err.status_code == 502
        detail = r_err.json()["detail"]
        assert "tok123" not in detail
        assert "AIzaSyFakeKey999" not in detail
        assert "***REDACTED***" in detail
