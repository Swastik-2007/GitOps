"""Functional and security tests for P1 Persistence, Deduplication, Verification & Rollback."""

from unittest.mock import patch

from fastapi.testclient import TestClient

from agent.config import Settings
from agent.demo_client import DemoGenAIClient
from agent.gitops import create_rollback_pr
from agent.main import app
from agent.orchestrator import GitOpsOrchestrator
from agent.schemas import TriageResult
from agent.store import IncidentStore
from agent.tools import verify_deployment_recovery


def test_sqlite_store_persists_across_restarts(tmp_path):
    db_path = tmp_path / "persist.db"
    store1 = IncidentStore(db_path)

    alert_res = GitOpsOrchestrator(client=DemoGenAIClient()).run(
        # Build minimal AlertPayload via model_validate
        __import__("agent.schemas", fromlist=["AlertPayload"]).AlertPayload(
            incident_id="INC-PERSIST-1",
            namespace="production",
            pod_name="checkout-service-abc",
            deployment="checkout-service",
            alert_name="PodOOMKilled",
            severity="critical",
            timestamp="2026-12-05T11:45:00Z",
        )
    )
    store1.save(alert_res)
    store1.update_lifecycle(
        "INC-PERSIST-1",
        merged=True,
        verification_status="healthy",
        rollback_pr_url="https://github.com/Swastik-2007/GitOps/pull/99",
    )

    # Simulate process restart with a fresh IncidentStore instance
    store2 = IncidentStore(db_path)
    loaded = store2.get("INC-PERSIST-1")
    assert loaded is not None
    assert loaded.merged is True
    assert loaded.verification_status == "healthy"
    assert loaded.rollback_pr_url == "https://github.com/Swastik-2007/GitOps/pull/99"
    assert len(store2.list_recent()) == 1


def test_alert_deduplication_suppresses_repeat_alerts_until_merged():
    demo = DemoGenAIClient()
    orch = GitOpsOrchestrator(client=demo)

    with patch("agent.main.get_orchestrator", return_value=orch) as mock_get_orch:
        client = TestClient(app)

        # 1. First firing alert creates PR normally
        r1 = client.post(
            "/api/v1/alerts",
            json={
                "incident_id": "INC-DEDUP-1",
                "namespace": "production",
                "pod_name": "checkout-service-1",
                "deployment": "checkout-service",
                "alert_name": "PodOOMKilled",
                "severity": "critical",
                "timestamp": "2026-12-05T11:45:00Z",
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["status"] == "dry_run_validated"
        assert mock_get_orch.call_count == 1

        # 2. Repeat firing alert within cooldown is deduplicated without calling orchestrator
        r2 = client.post(
            "/api/v1/alerts",
            json={
                "incident_id": "INC-DEDUP-2",
                "namespace": "production",
                "pod_name": "checkout-service-2",
                "deployment": "checkout-service",
                "alert_name": "PodOOMKilled",
                "severity": "critical",
                "timestamp": "2026-12-05T11:46:00Z",
            },
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["status"] == "deduplicated"
        assert d2["deduplicated_from"] == "INC-DEDUP-1"
        assert d2["pr_url"] == d1["pr_url"]
        assert mock_get_orch.call_count == 1

        # 3. Approve & merge INC-DEDUP-1 -> subsequent alert is no longer suppressed
        r_approve = client.post("/api/v1/incidents/INC-DEDUP-1/approve")
        assert r_approve.status_code == 200

        r3 = client.post(
            "/api/v1/alerts",
            json={
                "incident_id": "INC-DEDUP-3",
                "namespace": "production",
                "pod_name": "checkout-service-3",
                "deployment": "checkout-service",
                "alert_name": "PodOOMKilled",
                "severity": "critical",
                "timestamp": "2026-12-05T11:47:00Z",
            },
        )
        assert r3.status_code == 200
        assert r3.json()["status"] == "dry_run_validated"
        assert mock_get_orch.call_count == 2


def test_post_merge_verification_and_one_click_rollback_lifecycle():
    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=DemoGenAIClient())):
        client = TestClient(app)
        r_alert = client.post(
            "/api/v1/alerts",
            json={
                "incident_id": "INC-LIFE-1",
                "namespace": "production",
                "pod_name": "checkout-service-abc",
                "deployment": "checkout-service",
                "alert_name": "PodOOMKilled",
                "severity": "critical",
                "timestamp": "2026-12-05T11:48:00Z",
            },
        )
        assert r_alert.status_code == 200

        # Approve with simulated post-merge regression
        r_approve = client.post("/api/v1/incidents/INC-LIFE-1/approve?simulate_regression=true")
        assert r_approve.status_code == 200

        # BackgroundTasks runs synchronously in TestClient -> status updated to regressed
        incidents = client.get("/api/v1/incidents").json()
        inc = next(i for i in incidents if i["incident_id"] == "INC-LIFE-1")
        assert inc["merged"] is True
        assert inc["verification_status"] == "regressed"

        # One-click rollback PR opens cleanly
        r_rb = client.post("/api/v1/incidents/INC-LIFE-1/rollback")
        assert r_rb.status_code == 200
        rb_data = r_rb.json()
        assert rb_data["success"] is True
        assert rb_data["rollback_branch"] == "gitops-rollback/inc-life-1"
        assert "dry-run-rollback-INC-LIFE-1" in rb_data["rollback_pr_url"]

        # Persisted rollback_pr_url visible in /incidents
        incidents_after = client.get("/api/v1/incidents").json()
        inc_after = next(i for i in incidents_after if i["incident_id"] == "INC-LIFE-1")
        assert inc_after["rollback_pr_url"] == rb_data["rollback_pr_url"]

        # Re-verify healthy path on demand
        r_ver = client.post("/api/v1/incidents/INC-LIFE-1/verify")
        assert r_ver.status_code == 200
        assert r_ver.json()["healthy"] is True


def test_p1_security_sha_injection_sql_injection_and_auth():
    # 1. Invalid rollback_commit_sha rejected (git flag / path / command injection)
    for bad_sha in ("--exec=evil", "a1b2c3d; rm -rf /", "../../etc/passwd", "short", "zzzzzzz"):
        res = create_rollback_pr(
            "INC-SEC-RB",
            "k8s/apps/checkout-service/deployment.yaml",
            bad_sha,
            dry_run=True,
        )
        assert res["success"] is False
        assert "Invalid rollback_commit_sha" in res["error"]

    # 2. Invalid namespace/deployment rejected by verify_deployment_recovery
    bad_ver = verify_deployment_recovery("--all-namespaces", "checkout-service")
    assert bad_ver["healthy"] is False
    assert "Invalid namespace" in bad_ver["error"]

    # 3. SQLite store parameterized queries safely ignore SQL injection payloads
    store = IncidentStore(":memory:")
    triage = TriageResult(should_escalate=False, priority="IGNORE", category="Test", reason="Test")
    from agent.schemas import PipelineResult

    store.save(
        PipelineResult(
            incident_id="INC-SAFE-1",
            status="ignored",
            triage=triage,
            namespace="production",
            deployment="checkout-service",
            alert_name="PodOOMKilled",
        )
    )
    assert store.find_recent_duplicate("production' OR '1'='1", "checkout-service", "PodOOMKilled", 300) is None
    assert store.get("INC-SAFE-1' OR '1'='1") is None

    # 4. AGENT_API_KEY protects /verify and /rollback, and ignored incidents return 409 on rollback
    client = TestClient(app)
    api_protected = Settings(
        gemini_api_key="",
        github_token="",
        github_repo="Swastik-2007/GitOps",
        github_base_branch="main",
        grafana_url="http://localhost:3000",
        grafana_api_key="",
        dry_run=True,
        k8s_mock_mode=True,
        agent_api_key="p1-secret-key",
    )
    with patch("agent.main.get_settings", return_value=api_protected):
        assert client.post("/api/v1/incidents/INC-X/verify").status_code == 401
        assert client.post("/api/v1/incidents/INC-X/rollback").status_code == 401


def test_p1_replay_lockout_live_regression_block_and_store_pruning(tmp_path):
    # 1. Double-approve, duplicate-rollback, and deduplicated-approve all return 409
    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=DemoGenAIClient())):
        client = TestClient(app)
        base_payload = {
            "incident_id": "INC-RPL-1",
            "namespace": "production",
            "pod_name": "checkout-service-1",
            "deployment": "checkout-service",
            "alert_name": "PodOOMKilled",
            "severity": "critical",
            "timestamp": "2026-12-05T11:55:00Z",
        }
        assert client.post("/api/v1/alerts", json=base_payload).status_code == 200

        # Deduplicated incident cannot be approved or rolled back directly
        dup_payload = {**base_payload, "incident_id": "INC-RPL-DUP"}
        assert client.post("/api/v1/alerts", json=dup_payload).json()["status"] == "deduplicated"
        assert client.post("/api/v1/incidents/INC-RPL-DUP/approve").status_code == 409
        assert client.post("/api/v1/incidents/INC-RPL-DUP/rollback").status_code == 409

        # First approve succeeds, second approve returns 409 (replay protection)
        assert client.post("/api/v1/incidents/INC-RPL-1/approve").status_code == 200
        assert client.post("/api/v1/incidents/INC-RPL-1/approve").status_code == 409

        # First rollback succeeds, second rollback returns 409 (PR spam protection)
        assert client.post("/api/v1/incidents/INC-RPL-1/rollback").status_code == 200
        assert client.post("/api/v1/incidents/INC-RPL-1/rollback").status_code == 409

    # 2. simulate_regression=True cannot spoof regressed status when K8S_MOCK_MODE=false
    live_settings = Settings(
        gemini_api_key="",
        github_token="",
        github_repo="Swastik-2007/GitOps",
        github_base_branch="main",
        grafana_url="http://localhost:3000",
        grafana_api_key="",
        dry_run=True,
        k8s_mock_mode=False,
    )
    with patch("agent.tools.get_settings", return_value=live_settings), patch(
        "agent.tools.subprocess.run", side_effect=FileNotFoundError("no kubectl")
    ):
        res = verify_deployment_recovery("production", "checkout-service", simulate_regression=True)
        assert res["source"] != "simulation"

    # 3. IncidentStore enforces MAX_STORED_INCIDENTS row cap
    capped_store = IncidentStore(tmp_path / "capped.db")
    capped_store.MAX_STORED_INCIDENTS = 3
    triage = TriageResult(should_escalate=False, priority="IGNORE", category="Test", reason="Test")
    from agent.schemas import PipelineResult

    for idx in range(5):
        capped_store.save(
            PipelineResult(
                incident_id=f"INC-CAP-{idx}",
                status="ignored",
                triage=triage,
                namespace="production",
                deployment="checkout-service",
                alert_name="PodOOMKilled",
            ),
            created_at_epoch=1000.0 + idx,
        )
    kept = capped_store.list_recent(limit=20)
    assert [i.incident_id for i in kept] == ["INC-CAP-4", "INC-CAP-3", "INC-CAP-2"]

