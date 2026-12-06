"""Functional and security tests for P3 Slack/Discord Notifications and K8s setup script."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from agent.config import Settings
from agent.demo_client import DemoGenAIClient
from agent.main import app
from agent.notifications import (
    build_discord_payload,
    build_slack_payload,
    notify_incident_event,
    sanitize_notification_text,
    validate_notification_webhook_url,
)
from agent.orchestrator import GitOpsOrchestrator

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_notification_webhook_ssrf_allowlist_and_sanitization():
    ok_slack, _ = validate_notification_webhook_url(
        "https://hooks.slack.com/services/T000/B000/SECRET", "slack"
    )
    ok_discord, _ = validate_notification_webhook_url(
        "https://discord.com/api/webhooks/123456789/token", "discord"
    )
    assert ok_slack is True
    assert ok_discord is True

    # SSRF, non-HTTPS, credentialed URLs, and wrong paths/domains blocked
    bad_slack_urls = (
        "http://hooks.slack.com/services/T000/B000/SECRET",
        "https://169.254.169.254/latest/meta-data",
        "http://127.0.0.1:8000/internal",
        "https://evil.example/services/T000/B000/SECRET",
        "https://user:pass@hooks.slack.com/services/T000/B000/SECRET",
        "https://hooks.slack.com:8443/services/T000/B000/SECRET",
        "https://hooks.slack.com/api/chat.postMessage",
    )
    for url in bad_slack_urls:
        ok, _ = validate_notification_webhook_url(url, "slack")
        assert ok is False, f"Expected Slack block for {url}"

    for url in ("https://discord.com/users/123", "https://evil.com/api/webhooks/1/2"):
        ok, _ = validate_notification_webhook_url(url, "discord")
        assert ok is False, f"Expected Discord block for {url}"

    # Mention injection & secret redaction
    dirty = "Crash @everyone <!channel> Bearer tok123 xoxb-12345-abc AIzaSyDummy999"
    clean = sanitize_notification_text(dirty)
    assert "@everyone" not in clean
    assert "<!channel>" not in clean
    assert "tok123" not in clean
    assert "xoxb-12345-abc" not in clean
    assert "AIzaSyDummy999" not in clean
    assert "***REDACTED***" in clean

    # Unsafe javascript: PR link stripped from payloads
    slack_p = build_slack_payload(
        title="Alert @here",
        incident_id="INC-1",
        target="production/checkout-service",
        status="remediated_pr_opened",
        summary="Root cause summary",
        pr_url="javascript:alert(1)",
    )
    assert "javascript:" not in slack_p["text"]
    assert "@here" not in slack_p["text"]

    discord_p = build_discord_payload(
        title="Alert",
        incident_id="INC-1",
        target="production/checkout-service",
        status="failed",
        summary="Failed",
        pr_url="https://github.com/Swastik-2007/GitOps/pull/10",
    )
    assert discord_p["embeds"][0]["url"] == "https://github.com/Swastik-2007/GitOps/pull/10"


def test_notify_incident_event_dispatch_and_ssrf_block():
    # 1. Valid webhooks dispatch cleanly
    cfg = Settings(
        gemini_api_key="",
        github_token="",
        github_repo="Swastik-2007/GitOps",
        github_base_branch="main",
        grafana_url="http://localhost:3000",
        grafana_api_key="",
        dry_run=True,
        k8s_mock_mode=True,
        slack_webhook_url="https://hooks.slack.com/services/T1/B1/S1",
        discord_webhook_url="https://discord.com/api/webhooks/111/222",
    )
    with patch("agent.notifications.get_settings", return_value=cfg), patch(
        "agent.notifications.httpx.post", return_value=SimpleNamespace(status_code=200)
    ) as mock_post:
        res = notify_incident_event(
            title="[P1] PodOOMKilled",
            incident_id="INC-NOTIFY-1",
            target="production/checkout-service",
            status="dry_run_validated",
            summary="OOMKilled at 128Mi",
            pr_url="https://github.com/Swastik-2007/GitOps/pull/1",
        )
        assert res == {"slack": "sent", "discord": "sent"}
        assert mock_post.call_count == 2

    # 2. SSRF URL never makes an outbound HTTP call
    ssrf_cfg = Settings(
        gemini_api_key="",
        github_token="",
        github_repo="Swastik-2007/GitOps",
        github_base_branch="main",
        grafana_url="http://localhost:3000",
        grafana_api_key="",
        dry_run=True,
        k8s_mock_mode=True,
        slack_webhook_url="http://169.254.169.254/latest/meta-data",
        discord_webhook_url="https://127.0.0.1/api/webhooks/1/2",
    )
    with patch("agent.notifications.get_settings", return_value=ssrf_cfg), patch(
        "agent.notifications.httpx.post"
    ) as mock_post2:
        res2 = notify_incident_event(
            title="Test",
            incident_id="INC-SSRF",
            target="production/app",
            status="failed",
            summary="Test",
        )
        assert res2 == {"slack": "blocked", "discord": "blocked"}
        assert mock_post2.call_count == 0

    # 3. End-to-end /api/v1/alerts invokes notify_incident_event
    with patch("agent.main.get_orchestrator", return_value=GitOpsOrchestrator(client=DemoGenAIClient())), patch(
        "agent.main.notify_incident_event"
    ) as mock_notify:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/alerts",
            json={
                "incident_id": "INC-P3-E2E",
                "namespace": "production",
                "pod_name": "checkout-service-abc",
                "deployment": "checkout-service",
                "alert_name": "PodOOMKilled",
                "severity": "critical",
                "timestamp": "2026-12-05T19:00:00Z",
            },
        )
        assert resp.status_code == 200
        assert mock_notify.call_count == 1


def test_setup_local_k8s_shell_script_valid_and_executable():
    script_path = REPO_ROOT / "scripts" / "setup_local_k8s.sh"
    assert script_path.exists()
    assert os.access(script_path, os.X_OK)
    content = script_path.read_text(encoding="utf-8")
    assert "set -euo pipefail" in content
    proc = subprocess.run(["bash", "-n", str(script_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
