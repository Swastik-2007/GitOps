"""FastAPI entrypoint for the GitOps Self-Healing Cluster Assistant."""

import asyncio
import hmac
import logging
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from agent.config import get_settings
from agent.demo_client import DemoGenAIClient
from agent.events import event_bus
from agent.gitops import approve_and_merge_pr
from agent.orchestrator import GitOpsOrchestrator
from agent.schemas import (
    AlertmanagerAlert,
    AlertmanagerWebhookPayload,
    AlertmanagerWebhookResponse,
    AlertPayload,
    PipelineResult,
    validate_k8s_identifier,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("gitops-agent")

MAX_INCIDENTS = 200
_incidents: list[PipelineResult] = []

_SECRET_REDACTION_PATTERNS = (
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|AIza[0-9A-Za-z\-_]+)\b"),
)


def _redact_secrets(text: str) -> str:
    """Mask common API keys and bearer tokens before logging or emitting SSE errors."""
    redacted = text
    for pattern in _SECRET_REDACTION_PATTERNS:
        redacted = pattern.sub(lambda m: f"{m.group(1)[:6]}***REDACTED***", redacted)
    return redacted


def _record_incident(result: PipelineResult) -> None:
    """Prepend incident to bounded in-memory ring buffer."""
    _incidents.insert(0, result)
    if len(_incidents) > MAX_INCIDENTS:
        del _incidents[MAX_INCIDENTS:]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Bind the running asyncio event loop to the SSE EventBus."""
    event_bus.set_loop(asyncio.get_running_loop())
    yield


app = FastAPI(
    title="GitOps Self-Healing Cluster Assistant",
    version="1.0.0",
    description="Gemini Interactions API multi-agent SRE orchestrator",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization", "X-Alertmanager-Secret", "X-API-Key"],
)


def get_orchestrator() -> GitOpsOrchestrator:
    """Dependency provider for GitOpsOrchestrator (falls back to DemoGenAIClient if no API key)."""
    settings = get_settings()
    if not settings.gemini_api_key or settings.gemini_api_key == "your_gemini_api_key_here":
        logger.info("GEMINI_API_KEY not set; using DemoGenAIClient for local simulation")
        return GitOpsOrchestrator(client=DemoGenAIClient())
    return GitOpsOrchestrator()


def _run_pipeline_task(alert: AlertPayload) -> None:
    """Execute orchestrator pipeline and store result, emitting pipeline_error on failure."""
    try:
        orchestrator = get_orchestrator()
        result = orchestrator.run(alert)
        _record_incident(result)
    except Exception as exc:
        logger.exception("Pipeline execution failed for %s", alert.incident_id)
        event_bus.publish_sync(
            "pipeline_error",
            alert.incident_id,
            {"error": _redact_secrets(str(exc))},
        )


@app.get("/health")
def health() -> dict[str, str]:
    """Service health check."""
    return {"status": "healthy", "service": "gitops-self-healing-agent"}


@app.get("/api/v1/stream")
async def stream_events() -> StreamingResponse:
    """Server-Sent Events endpoint for real-time SRE dashboard updates."""
    return StreamingResponse(
        event_bus.stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _verify_agent_api_key(request: Request) -> None:
    """Verify optional AGENT_API_KEY via constant-time comparison when configured."""
    api_key = get_settings().agent_api_key
    if not api_key:
        return

    header_key = request.headers.get("X-API-Key", "")
    auth_header = request.headers.get("Authorization", "")
    bearer_key = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""

    provided = header_key or bearer_key
    if not provided or not hmac.compare_digest(provided, api_key):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


def _verify_alertmanager_secret(request: Request) -> None:
    """Verify optional Alertmanager webhook secret via constant-time comparison."""
    secret = get_settings().alertmanager_webhook_secret
    if not secret:
        return

    header_secret = request.headers.get("X-Alertmanager-Secret", "")
    auth_header = request.headers.get("Authorization", "")
    bearer_secret = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""

    provided = header_secret or bearer_secret
    if not provided or not hmac.compare_digest(provided, secret):
        raise HTTPException(status_code=401, detail="Invalid or missing Alertmanager webhook secret")


def _derive_deployment_name(labels: dict[str, str], pod_name: str) -> str:
    """Derive Kubernetes Deployment name from labels or standard Pod name suffixes."""
    for key in ("deployment", "app", "app_kubernetes_io_name"):
        if labels.get(key):
            return labels[key]
    parts = pod_name.rsplit("-", 2)
    if len(parts) == 3 and len(parts[2]) >= 4:
        return parts[0]
    return pod_name


def _alertmanager_to_alert_payload(
    item: AlertmanagerAlert,
    common_labels: dict[str, str],
    common_annotations: dict[str, str],
) -> AlertPayload:
    """Translate a Prometheus Alertmanager alert item into a validated AlertPayload."""
    labels = {**common_labels, **item.labels}
    annotations = {**common_annotations, **item.annotations}

    pod_name = labels.get("pod") or labels.get("pod_name") or labels.get("deployment") or "unknown-pod"
    deployment = _derive_deployment_name(labels, pod_name)
    namespace = labels.get("namespace", "default")
    alert_name = labels.get("alertname") or labels.get("alert_name") or "UnknownAlert"
    severity = labels.get("severity", "warning")
    timestamp = item.startsAt or datetime.now(timezone.utc).isoformat()
    summary = annotations.get("summary") or annotations.get("description")

    fp = re.sub(r"[^a-zA-Z0-9_-]", "", item.fingerprint or "")
    incident_id = f"INC-AM-{fp[:10].upper()}" if fp else f"INC-AM-{uuid.uuid4().hex[:8].upper()}"

    return AlertPayload(
        incident_id=incident_id,
        namespace=namespace,
        pod_name=pod_name,
        deployment=deployment,
        alert_name=alert_name,
        severity=severity,
        timestamp=timestamp,
        summary=summary,
    )


@app.post("/api/v1/alerts", response_model=PipelineResult)
def receive_alert(alert: AlertPayload, request: Request) -> PipelineResult:
    """Receive Alertmanager webhook JSON and execute the 4-step Gemini workflow."""
    _verify_agent_api_key(request)
    orchestrator = get_orchestrator()
    result = orchestrator.run(alert)
    _record_incident(result)
    return result


@app.post("/api/v1/webhooks/alertmanager", response_model=AlertmanagerWebhookResponse)
def receive_alertmanager_webhook(
    payload: AlertmanagerWebhookPayload, request: Request
) -> AlertmanagerWebhookResponse:
    """Receive native Prometheus Alertmanager v4 webhook JSON and process firing alerts."""
    _verify_alertmanager_secret(request)

    firing_payloads: list[AlertPayload] = []
    ignored_resolved = 0
    for item in payload.alerts:
        if item.status == "resolved":
            ignored_resolved += 1
            continue
        try:
            firing_payloads.append(
                _alertmanager_to_alert_payload(
                    item, payload.commonLabels, payload.commonAnnotations
                )
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    results: list[PipelineResult] = []
    if firing_payloads:
        orchestrator = get_orchestrator()
        for alert_payload in firing_payloads:
            result = orchestrator.run(alert_payload)
            _record_incident(result)
            results.append(result)

    return AlertmanagerWebhookResponse(
        received=len(payload.alerts),
        processed=len(results),
        ignored_resolved=ignored_resolved,
        results=results,
    )


@app.post("/api/v1/simulate-oom")
def simulate_oom(background_tasks: BackgroundTasks, request: Request) -> dict[str, str]:
    """Trigger a synthetic PodOOMKilled alert into the pipeline asynchronously."""
    _verify_agent_api_key(request)
    incident_id = f"INC-OOM-{uuid.uuid4().hex[:6].upper()}"
    alert = AlertPayload(
        incident_id=incident_id,
        namespace="production",
        pod_name="checkout-service-7d9f-abc",
        deployment="checkout-service",
        alert_name="PodOOMKilled",
        severity="critical",
        timestamp=datetime.now(timezone.utc).isoformat(),
    )
    background_tasks.add_task(_run_pipeline_task, alert)
    return {"incident_id": incident_id, "status": "queued"}


@app.post("/api/v1/incidents/{incident_id}/approve")
def approve_incident_pr(incident_id: str, request: Request) -> dict:
    """Approve and merge the GitOps Pull Request for an incident."""
    _verify_agent_api_key(request)
    try:
        safe_id = validate_k8s_identifier(incident_id, "incident_id")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    incident = next((inc for inc in _incidents if inc.incident_id == safe_id), None)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"Incident {safe_id} not found")
    if incident.status == "failed" or (
        incident.policy_report is not None and not incident.policy_report.passed
    ):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot approve incident {safe_id}: policy validation failed",
        )

    merge_result = approve_and_merge_pr(
        incident_id=safe_id,
        pr_branch=incident.pr_branch,
        pr_url=incident.pr_url,
        dry_run=incident.dry_run,
    )
    if not merge_result.get("success"):
        raise HTTPException(status_code=502, detail=merge_result.get("error", "Merge failed"))

    event_bus.publish_sync("pr_approved", safe_id, merge_result)
    return merge_result


@app.get("/api/v1/incidents", response_model=list[PipelineResult])
def list_incidents() -> list[PipelineResult]:
    """Return processed incidents (most recent first)."""
    return _incidents
