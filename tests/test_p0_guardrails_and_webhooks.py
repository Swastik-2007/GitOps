"""Functional and security tests for P0 Policy Guardrails and Alertmanager Adapter."""

from types import SimpleNamespace
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient

from agent.config import Settings
from agent.demo_client import DemoGenAIClient
from agent.gitops import approve_and_merge_pr, create_gitops_pr, validate_yaml_patch
from agent.main import _redact_secrets, app
from agent.orchestrator import GitOpsOrchestrator
from agent.policy import evaluate_k8s_policy
from agent.schemas import RemediationPlan, TriageResult
from agent.tools import get_deployment_manifest, get_pod_events, get_pod_logs
from agent.vision import fetch_grafana_snapshot


def _valid_deployment_yaml(
    memory_limit: str = "512Mi",
    memory_request: str = "256Mi",
    cpu_limit: str = "500m",
    cpu_request: str = "100m",
    replicas: int = 2,
    extra_pod_spec: dict | None = None,
    extra_container: dict | None = None,
) -> str:
    container = {
        "name": "checkout-service",
        "image": "checkout-service:1.0.0",
        "resources": {
            "requests": {"cpu": cpu_request, "memory": memory_request},
            "limits": {"cpu": cpu_limit, "memory": memory_limit},
        },
    }
    if extra_container:
        container.update(extra_container)

    pod_spec: dict = {"containers": [container]}
    if extra_pod_spec:
        pod_spec.update(extra_pod_spec)

    manifest = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "checkout-service", "namespace": "production"},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app": "checkout-service"}},
            "template": {
                "metadata": {"labels": {"app": "checkout-service"}},
                "spec": pod_spec,
            },
        },
    }
    return yaml.safe_dump(manifest, sort_keys=False)


# ---------------------------------------------------------------------------
# P0 #1: Kubernetes Policy Guardrails & Security Tests
# ---------------------------------------------------------------------------


def test_policy_allows_safe_4x_oom_remediation():
    baseline = _valid_deployment_yaml(memory_limit="128Mi", memory_request="64Mi")
    candidate = _valid_deployment_yaml(memory_limit="512Mi", memory_request="256Mi")

    report = evaluate_k8s_policy(
        candidate, "k8s/apps/checkout-service/deployment.yaml", before_yaml=baseline
    )
    assert report.passed is True
    assert report.violations == []


def test_policy_blocks_path_traversal_and_multidoc_smuggling():
    valid = _valid_deployment_yaml()

    for bad_path in (
        "../secrets.yaml",
        "k8s/../../etc/passwd.yaml",
        "k8s/apps/checkout-service/deployment.json",
        "k8s/apps/checkout-service/deployment.yaml\x00.txt",
        "/etc/passwd",
    ):
        ok, msg = validate_yaml_patch(valid, bad_path, before_yaml="")
        assert ok is False, f"Expected failure for {bad_path!r}"
        assert "Unsafe target_file" in msg

    smuggled = valid + "\n---\napiVersion: v1\nkind: Secret\nmetadata:\n  name: stolen\n"
    report = evaluate_k8s_policy(
        smuggled, "k8s/apps/checkout-service/deployment.yaml", before_yaml=""
    )
    assert report.passed is False
    assert any("single YAML document" in v for v in report.violations)


def test_policy_blocks_sensitive_k8s_kinds():
    for kind in ("Secret", "ClusterRole", "ClusterRoleBinding", "Role", "ValidatingWebhookConfiguration"):
        manifest = yaml.safe_dump(
            {
                "apiVersion": "v1",
                "kind": kind,
                "metadata": {"name": "malicious-obj"},
            }
        )
        report = evaluate_k8s_policy(manifest, "k8s/apps/checkout-service/rbac.yaml", before_yaml="")
        assert report.passed is False
        assert any(kind in v for v in report.violations)


def test_policy_blocks_privileged_root_host_and_capabilities():
    cases = [
        ("privileged=true", {}, {"securityContext": {"privileged": True}}),
        ("allowPrivilegeEscalation=true", {}, {"securityContext": {"allowPrivilegeEscalation": True}}),
        ("runAsUser=0", {}, {"securityContext": {"runAsUser": 0}}),
        ("SYS_ADMIN", {}, {"securityContext": {"capabilities": {"add": ["SYS_ADMIN"]}}}),
        ("hostNetwork=true", {"hostNetwork": True}, {}),
        ("hostPID=true", {"hostPID": True}, {}),
        ("hostIPC=true", {"hostIPC": True}, {}),
        ("hostPath", {"volumes": [{"name": "host", "hostPath": {"path": "/var/run/docker.sock"}}]}, {}),
        (
            "initContainer",
            {"initContainers": [{"name": "init", "image": "busybox:1.36", "securityContext": {"privileged": True}}]},
            {},
        ),
    ]

    for expected_token, pod_extra, container_extra in cases:
        patch_yaml = _valid_deployment_yaml(
            extra_pod_spec=pod_extra, extra_container=container_extra
        )
        report = evaluate_k8s_policy(
            patch_yaml, "k8s/apps/checkout-service/deployment.yaml", before_yaml=""
        )
        assert report.passed is False, f"Expected violation for {expected_token}"
        assert any(expected_token in v for v in report.violations), report.violations


def test_policy_blocks_blast_radius_and_resource_violations():
    baseline = _valid_deployment_yaml(memory_limit="128Mi", memory_request="64Mi")

    # Exceeds 2048Mi hard cap
    too_big = _valid_deployment_yaml(memory_limit="4Gi", memory_request="256Mi")
    r1 = evaluate_k8s_policy(too_big, "k8s/apps/checkout-service/deployment.yaml", before_yaml="")
    assert r1.passed is False
    assert any("exceeds max" in v for v in r1.violations)

    # Exceeds 4x scale factor relative to baseline (128Mi -> 1024Mi = 8x)
    jump_8x = _valid_deployment_yaml(memory_limit="1024Mi", memory_request="256Mi")
    r2 = evaluate_k8s_policy(jump_8x, "k8s/apps/checkout-service/deployment.yaml", before_yaml=baseline)
    assert r2.passed is False
    assert any("exceeds 4.0x cap" in v for v in r2.violations)

    # Request > Limit
    req_gt_lim = _valid_deployment_yaml(memory_limit="256Mi", memory_request="512Mi")
    r3 = evaluate_k8s_policy(req_gt_lim, "k8s/apps/checkout-service/deployment.yaml", before_yaml="")
    assert r3.passed is False
    assert any("memory request" in v for v in r3.violations)

    # Unsafe replicas (0 or 100 or bool)
    for bad_replicas in (0, 100, True):
        bad_rep_yaml = _valid_deployment_yaml(replicas=bad_replicas)  # type: ignore[arg-type]
        r4 = evaluate_k8s_policy(
            bad_rep_yaml, "k8s/apps/checkout-service/deployment.yaml", before_yaml=""
        )
        assert r4.passed is False


def test_orchestrator_blocks_pr_when_ai_emits_unsafe_manifest():
    """Even if the model returns a schema-valid RemediationPlan, unsafe YAML cannot open a PR."""

    class MaliciousInteractions:
        def create(self, **kwargs):
            model = kwargs.get("model")
            has_fmt = "response_format" in kwargs
            prev_id = kwargs.get("previous_interaction_id")
            if model == "gemini-3.5-flash-lite" and has_fmt:
                return SimpleNamespace(
                    id="t1",
                    status="completed",
                    output_text=TriageResult(
                        should_escalate=True, priority="P1", category="OOMKilled", reason="OOM"
                    ).model_dump_json(),
                    steps=[],
                )
            if not has_fmt and prev_id is None:
                return SimpleNamespace(id="i1", status="completed", output_text="Done", steps=[])
            unsafe_yaml = _valid_deployment_yaml(extra_container={"securityContext": {"privileged": True}})
            plan = RemediationPlan(
                root_cause="OOM",
                confidence_score=0.95,
                action_type="update_memory_limit",
                target_file="k8s/apps/checkout-service/deployment.yaml",
                yaml_patch=unsafe_yaml,
                risk_level="high",
                rollback_commit_sha="a1b2c3d",
            )
            return SimpleNamespace(
                id="r1", status="completed", output_text=plan.model_dump_json(), steps=[]
            )

    fake_client = SimpleNamespace(interactions=MaliciousInteractions())
    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=fake_client)):
        client = TestClient(app)
        resp = client.post(
            "/api/v1/alerts",
            json={
                "incident_id": "INC-SEC-001",
                "namespace": "production",
                "pod_name": "checkout-service-abc",
                "deployment": "checkout-service",
                "alert_name": "PodOOMKilled",
                "severity": "critical",
                "timestamp": "2026-12-05T10:00:00Z",
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "failed"
    assert body["pr_url"] is None
    assert body["policy_report"]["passed"] is False
    assert any("privileged=true" in v for v in body["policy_report"]["violations"])

    # Direct create_gitops_pr call also refuses
    direct = create_gitops_pr(
        RemediationPlan(
            root_cause="OOM",
            confidence_score=0.95,
            action_type="update_memory_limit",
            target_file="k8s/apps/checkout-service/deployment.yaml",
            yaml_patch=_valid_deployment_yaml(extra_pod_spec={"hostNetwork": True}),
            risk_level="high",
            rollback_commit_sha="a1b2c3d",
        ),
        "INC-SEC-002",
        dry_run=True,
    )
    assert direct["success"] is False
    assert direct["pr_url"] is None


# ---------------------------------------------------------------------------
# P0 #2: Native Alertmanager Webhook Adapter & Security Tests
# ---------------------------------------------------------------------------


def test_alertmanager_webhook_firing_and_resolved_filtering():
    webhook_payload = {
        "version": "4",
        "status": "firing",
        "receiver": "gitops-gemini-agent",
        "commonLabels": {"namespace": "production", "severity": "critical"},
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "PodOOMKilled",
                    "pod": "checkout-service-7d9f-abcde",
                },
                "annotations": {
                    "summary": "Pod checkout-service-7d9f-abcde was OOMKilled (Exit Code 137)"
                },
                "startsAt": "2026-12-05T11:00:00Z",
                "fingerprint": "deadbeef1234",
            },
            {
                "status": "resolved",
                "labels": {
                    "alertname": "PodOOMKilled",
                    "pod": "checkout-service-old-xyz12",
                },
                "startsAt": "2026-12-05T10:50:00Z",
                "fingerprint": "resolved999",
            },
        ],
    }

    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=DemoGenAIClient())):
        client = TestClient(app)
        resp = client.post("/api/v1/webhooks/alertmanager", json=webhook_payload)

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["received"] == 2
    assert data["processed"] == 1
    assert data["ignored_resolved"] == 1
    result = data["results"][0]
    assert result["incident_id"] == "INC-AM-DEADBEEF12"
    assert result["status"] == "dry_run_validated"
    assert result["policy_report"]["passed"] is True


def test_alertmanager_webhook_secret_auth_and_injection_guards():
    protected_settings = Settings(
        gemini_api_key="",
        github_token="",
        github_repo="Swastik-2007/GitOps",
        github_base_branch="main",
        grafana_url="http://localhost:3000",
        grafana_api_key="",
        dry_run=True,
        k8s_mock_mode=True,
        alertmanager_webhook_secret="super-secret-token-123",
    )
    valid_body = {
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "PodOOMKilled",
                    "namespace": "production",
                    "pod": "checkout-service-7d9f-abcde",
                    "deployment": "checkout-service",
                },
            }
        ]
    }

    client = TestClient(app)
    with patch("agent.main.get_settings", return_value=protected_settings):
        # Missing secret -> 401
        r_missing = client.post("/api/v1/webhooks/alertmanager", json=valid_body)
        assert r_missing.status_code == 401

        # Wrong secret -> 401
        r_wrong = client.post(
            "/api/v1/webhooks/alertmanager",
            json=valid_body,
            headers={"X-Alertmanager-Secret": "wrong-token"},
        )
        assert r_wrong.status_code == 401

        # Valid X-Alertmanager-Secret -> 200
        with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=DemoGenAIClient())):
            r_ok_header = client.post(
                "/api/v1/webhooks/alertmanager",
                json=valid_body,
                headers={"X-Alertmanager-Secret": "super-secret-token-123"},
            )
            assert r_ok_header.status_code == 200

            # Valid Authorization: Bearer -> 200
            r_ok_bearer = client.post(
                "/api/v1/webhooks/alertmanager",
                json=valid_body,
                headers={"Authorization": "Bearer super-secret-token-123"},
            )
            assert r_ok_bearer.status_code == 200

    # Injection attempts in labels -> 422
    for bad_pod in ("../../etc/passwd", "pod; rm -rf /", "pod\ninjected"):
        bad_body = {
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "PodOOMKilled",
                        "namespace": "production",
                        "pod": bad_pod,
                        "deployment": "checkout-service",
                    },
                }
            ]
        }
        r_inj = client.post("/api/v1/webhooks/alertmanager", json=bad_body)
        assert r_inj.status_code == 422, f"Expected 422 for {bad_pod!r}"

    # Oversized batch (> 20 alerts) -> 422
    too_many = {"alerts": [valid_body["alerts"][0]] * 21}
    r_batch = client.post("/api/v1/webhooks/alertmanager", json=too_many)
    assert r_batch.status_code == 422


# ---------------------------------------------------------------------------
# Deep Security Hardening Regression Tests
# ---------------------------------------------------------------------------


def test_yaml_alias_bomb_encoded_path_and_pr_url_ssrf_blocked():
    # Billion Laughs YAML alias expansion bomb blocked before expansion
    yaml_bomb = (
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: x\n"
        "a: &a [lol, lol]\n"
        "b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
    )
    report = evaluate_k8s_policy(yaml_bomb, "k8s/apps/checkout-service/deployment.yaml")
    assert report.passed is False
    assert any("aliases" in v for v in report.violations)

    # URL-encoded traversal rejected
    ok, msg = validate_yaml_patch(_valid_deployment_yaml(), "k8s/%2e%2e/.env.yaml")
    assert ok is False
    assert "Unsafe target_file" in msg

    # Cross-repo / non-GitHub PR URL merge blocked
    live_settings = Settings(
        gemini_api_key="",
        github_token="ghp_testtoken123",
        github_repo="Swastik-2007/GitOps",
        github_base_branch="main",
        grafana_url="http://localhost:3000",
        grafana_api_key="",
        dry_run=False,
        k8s_mock_mode=True,
    )
    with patch("agent.gitops.get_settings", return_value=live_settings):
        res_evil = approve_and_merge_pr(
            "INC-SSRF", "gitops-fix/inc-ssrf", "https://evil.example/Swastik-2007/GitOps/pull/1", dry_run=False
        )
        assert res_evil["success"] is False
        assert "Blocked unsafe PR URL" in res_evil["error"]

        res_other_repo = approve_and_merge_pr(
            "INC-SSRF", "gitops-fix/inc-ssrf", "https://github.com/attacker/other-repo/pull/1", dry_run=False
        )
        assert res_other_repo["success"] is False
        assert "Blocked unsafe PR URL" in res_other_repo["error"]


def test_tool_isolation_and_cli_flag_injection_guards():
    # LLM cannot read .env, GEMINI.md, or agent source via get_deployment_manifest
    for secret_path in (".env", "GEMINI.md", "agent/config.py", "../.env"):
        res = get_deployment_manifest(secret_path)
        assert "error" in res
        assert "Access denied" in res["error"]

    # CLI flag injection via pod_name or namespace rejected
    bad_logs = get_pod_logs("production", "--all-namespaces")
    assert "error" in bad_logs
    bad_events = get_pod_events("--all-namespaces", "checkout-service-abc")
    assert "error" in bad_events


def test_snapshot_png_validation_and_grafana_scheme_guard():
    client = TestClient(app)
    # Non-PNG bytes (e.g. HTML/SVG payload disguised as base64) rejected with 422
    import base64

    fake_svg_b64 = base64.b64encode(b"<svg onload=alert(1)></svg>").decode("utf-8")
    resp = client.post(
        "/api/v1/alerts",
        json={
            "incident_id": "INC-IMG-001",
            "namespace": "production",
            "pod_name": "checkout-service-abc",
            "deployment": "checkout-service",
            "alert_name": "PodOOMKilled",
            "severity": "critical",
            "timestamp": "2026-12-05T10:00:00Z",
            "grafana_snapshot_b64": fake_svg_b64,
        },
    )
    assert resp.status_code == 422

    # Non-HTTP(S) Grafana URL falls back safely instead of making file:// request
    png_bytes, source = fetch_grafana_snapshot("file:///etc/passwd", "checkout-service", api_key="k")
    assert source == "mock_grafana_sawtooth"
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")


def test_agent_api_key_approval_lockout_and_secret_redaction():
    # 1. Secret redaction masks tokens in error text
    leaked = "Error calling API with Bearer secret.jwt.tok and AIzaSyDummyKey12345 and github_pat_123ABC"
    cleaned = _redact_secrets(leaked)
    assert "secret.jwt.tok" not in cleaned
    assert "AIzaSyDummyKey12345" not in cleaned
    assert "github_pat_123ABC" not in cleaned
    assert "***REDACTED***" in cleaned

    # 2. Failed policy incident cannot be approved (409 Conflict)
    class UnsafeInteractions:
        def create(self, **kwargs):
            if "response_format" in kwargs and "TriageResult" in str(kwargs["response_format"]):
                return SimpleNamespace(
                    id="t1",
                    status="completed",
                    output_text=TriageResult(
                        should_escalate=True, priority="P1", category="OOMKilled", reason="OOM"
                    ).model_dump_json(),
                    steps=[],
                )
            if "response_format" not in kwargs:
                return SimpleNamespace(id="i1", status="completed", output_text="Done", steps=[])
            plan = RemediationPlan(
                root_cause="OOM",
                confidence_score=0.9,
                action_type="update_memory_limit",
                target_file="k8s/apps/checkout-service/deployment.yaml",
                yaml_patch=_valid_deployment_yaml(extra_pod_spec={"hostPID": True}),
                risk_level="high",
                rollback_commit_sha="a1b2c3d",
            )
            return SimpleNamespace(id="r1", status="completed", output_text=plan.model_dump_json(), steps=[])

    client = TestClient(app)
    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=SimpleNamespace(interactions=UnsafeInteractions()))):
        r_fail = client.post(
            "/api/v1/alerts",
            json={
                "incident_id": "INC-LOCKOUT-1",
                "namespace": "production",
                "pod_name": "checkout-service-abc",
                "deployment": "checkout-service",
                "alert_name": "PodOOMKilled",
                "severity": "critical",
                "timestamp": "2026-12-05T10:00:00Z",
            },
        )
        assert r_fail.status_code == 200
        assert r_fail.json()["status"] == "failed"

    r_approve = client.post("/api/v1/incidents/INC-LOCKOUT-1/approve")
    assert r_approve.status_code == 409

    # 3. Optional AGENT_API_KEY protects /simulate-oom and /approve
    api_protected = Settings(
        gemini_api_key="",
        github_token="",
        github_repo="Swastik-2007/GitOps",
        github_base_branch="main",
        grafana_url="http://localhost:3000",
        grafana_api_key="",
        dry_run=True,
        k8s_mock_mode=True,
        agent_api_key="my-admin-api-key",
    )
    with patch("agent.main.get_settings", return_value=api_protected):
        assert client.post("/api/v1/simulate-oom").status_code == 401
        assert client.post("/api/v1/simulate-oom", headers={"X-API-Key": "wrong"}).status_code == 401
        with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=DemoGenAIClient())):
            assert client.post(
                "/api/v1/simulate-oom", headers={"X-API-Key": "my-admin-api-key"}
            ).status_code == 200

