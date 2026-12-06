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
from typing import Literal

from agent.config import get_settings
from agent.demo_client import DemoGenAIClient
from agent.events import event_bus
from agent.gitops import approve_and_merge_pr, create_rollback_pr
from agent.notifications import notify_incident_event
from agent.orchestrator import GitOpsOrchestrator
from agent.schemas import (
    AlertmanagerAlert,
    AlertmanagerWebhookPayload,
    AlertmanagerWebhookResponse,
    AlertPayload,
    IncidentChatRequest,
    IncidentChatResponse,
    PipelineResult,
    validate_k8s_identifier,
)
from agent.security import redact_secrets as _redact_secrets
from agent.store import IncidentStore
from agent.tools import verify_deployment_recovery

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("gitops-agent")

_store: IncidentStore | None = None
_store_db_path: str | None = None


def get_store() -> IncidentStore:
    """Return SQLite-backed IncidentStore, reinitializing if INCIDENT_DB_PATH changed."""
    global _store, _store_db_path
    db_path = get_settings().incident_db_path
    if _store is None or _store_db_path != db_path:
        _store = IncidentStore(db_path)
        _store_db_path = db_path
    return _store


def reset_store() -> None:
    """Clear cached IncidentStore handle (used in tests)."""
    global _store, _store_db_path
    _store = None
    _store_db_path = None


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


def _execute_or_dedup(alert: AlertPayload, *, allow_dedup: bool = True) -> PipelineResult:
    """Deduplicate repeat alerts against active unmerged PRs or run the orchestrator."""
    store = get_store()
    settings = get_settings()

    if allow_dedup:
        existing = store.find_recent_duplicate(
            namespace=alert.namespace,
            deployment=alert.deployment,
            alert_name=alert.alert_name,
            cooldown_seconds=settings.dedup_cooldown_seconds,
        )
        if existing is not None:
            dedup_result = PipelineResult(
                incident_id=alert.incident_id,
                status="deduplicated",
                triage=existing.triage,
                namespace=alert.namespace,
                deployment=alert.deployment,
                alert_name=alert.alert_name,
                investigation_summary=(
                    f"Deduplicated against active unmerged incident {existing.incident_id}."
                ),
                remediation=existing.remediation,
                policy_report=existing.policy_report,
                pr_url=existing.pr_url,
                pr_branch=existing.pr_branch,
                dry_run=existing.dry_run,
                deduplicated_from=existing.incident_id,
                telemetry={"deduplicated": True, "original_incident_id": existing.incident_id},
            )
            store.save(dedup_result)
            event_bus.publish_sync(
                "alert_deduplicated",
                alert.incident_id,
                {
                    "original_incident_id": existing.incident_id,
                    "pr_url": existing.pr_url,
                    "branch": existing.pr_branch,
                    "namespace": alert.namespace,
                    "deployment": alert.deployment,
                },
            )
            return dedup_result

    orchestrator = get_orchestrator()
    result = orchestrator.run(alert)
    store.save(result)
    if result.status != "ignored":
        summary_text = (
            result.remediation.root_cause
            if result.remediation
            else (result.investigation_summary or result.triage.reason)
        )
        notify_incident_event(
            title=f"[{result.triage.priority}] {alert.alert_name}",
            incident_id=result.incident_id,
            target=f"{alert.namespace}/{alert.deployment}",
            status=result.status,
            summary=summary_text,
            pr_url=result.pr_url,
        )
    return result


def _run_pipeline_task(alert: AlertPayload, *, allow_dedup: bool = False) -> None:
    """Execute orchestrator pipeline and persist result, emitting pipeline_error on failure."""
    try:
        _execute_or_dedup(alert, allow_dedup=allow_dedup)
    except Exception as exc:
        logger.exception("Pipeline execution failed for %s", alert.incident_id)
        event_bus.publish_sync(
            "pipeline_error",
            alert.incident_id,
            {"error": _redact_secrets(str(exc))},
        )


def _run_post_merge_verification(
    incident_id: str,
    namespace: str,
    deployment: str,
    *,
    simulate_regression: bool = False,
) -> dict:
    """Verify post-merge deployment recovery and update SQLite + SSE stream."""
    event_bus.publish_sync(
        "verification_started",
        incident_id,
        {"namespace": namespace, "deployment": deployment},
    )
    verification = verify_deployment_recovery(
        namespace=namespace,
        deployment=deployment,
        simulate_regression=simulate_regression,
    )
    status = "healthy" if verification.get("healthy") else "regressed"
    get_store().update_lifecycle(incident_id, verification_status=status)
    event_bus.publish_sync("verification_complete", incident_id, verification)
    notify_incident_event(
        title=f"Post-Merge Verification: {status.upper()}",
        incident_id=incident_id,
        target=f"{namespace}/{deployment}",
        status=status,
        summary=str(verification.get("message", "")),
    )
    return verification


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
    return _execute_or_dedup(alert, allow_dedup=True)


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

    results = [_execute_or_dedup(alert_payload, allow_dedup=True) for alert_payload in firing_payloads]

    return AlertmanagerWebhookResponse(
        received=len(payload.alerts),
        processed=len(results),
        ignored_resolved=ignored_resolved,
        results=results,
    )


_SCENARIO_MAP = {
    "oom": ("INC-OOM", "checkout-service-7d9f-abc", "PodOOMKilled"),
    "crashloop": ("INC-CRASH", "checkout-service-crashloop-91a", "CrashLoopBackOff"),
    "high_5xx": ("INC-5XX", "checkout-service-5xx-44b", "HighErrorRate5xx"),
}


@app.post("/api/v1/simulate")
def simulate_scenario(
    background_tasks: BackgroundTasks,
    request: Request,
    scenario: Literal["oom", "crashloop", "high_5xx"] = "oom",
) -> dict[str, str]:
    """Trigger a synthetic OOMKilled, CrashLoopBackOff, or HighErrorRate5xx incident."""
    _verify_agent_api_key(request)
    prefix, pod_name, alert_name = _SCENARIO_MAP[scenario]
    incident_id = f"{prefix}-{uuid.uuid4().hex[:6].upper()}"
    alert = AlertPayload(
        incident_id=incident_id,
        namespace="production",
        pod_name=pod_name,
        deployment="checkout-service",
        alert_name=alert_name,
        severity="critical",
        timestamp=datetime.now(timezone.utc).isoformat(),
    )
    background_tasks.add_task(_run_pipeline_task, alert, allow_dedup=False)
    return {"incident_id": incident_id, "scenario": scenario, "status": "queued"}


@app.post("/api/v1/simulate-oom")
def simulate_oom(background_tasks: BackgroundTasks, request: Request) -> dict[str, str]:
    """Trigger a synthetic PodOOMKilled alert into the pipeline asynchronously."""
    return simulate_scenario(background_tasks, request, scenario="oom")


@app.post("/api/v1/incidents/{incident_id}/approve")
def approve_incident_pr(
    incident_id: str,
    background_tasks: BackgroundTasks,
    request: Request,
    simulate_regression: bool = False,
) -> dict:
    """Approve and merge the GitOps Pull Request and trigger post-merge health verification."""
    _verify_agent_api_key(request)
    try:
        safe_id = validate_k8s_identifier(incident_id, "incident_id")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    store = get_store()
    incident = store.get(safe_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"Incident {safe_id} not found")
    if incident.status in ("failed", "ignored", "deduplicated") or (
        incident.policy_report is not None and not incident.policy_report.passed
    ):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot approve incident {safe_id}: status '{incident.status}' is not eligible",
        )
    if incident.merged:
        raise HTTPException(
            status_code=409,
            detail=f"Incident {safe_id} PR has already been merged",
        )

    merge_result = approve_and_merge_pr(
        incident_id=safe_id,
        pr_branch=incident.pr_branch,
        pr_url=incident.pr_url,
        dry_run=incident.dry_run,
    )
    if not merge_result.get("success"):
        raise HTTPException(
            status_code=502,
            detail=_redact_secrets(str(merge_result.get("error", "Merge failed"))),
        )

    store.update_lifecycle(safe_id, merged=True, verification_status="verifying")
    event_bus.publish_sync("pr_approved", safe_id, merge_result)

    ns = incident.namespace or "production"
    dep = incident.deployment or "checkout-service"
    background_tasks.add_task(
        _run_post_merge_verification,
        safe_id,
        ns,
        dep,
        simulate_regression=simulate_regression,
    )
    return {**merge_result, "verification_status": "verifying"}


@app.post("/api/v1/incidents/{incident_id}/verify")
def verify_incident_recovery(
    incident_id: str,
    request: Request,
    simulate_regression: bool = False,
) -> dict:
    """Run post-merge Kubernetes rollout/pod health verification on demand."""
    _verify_agent_api_key(request)
    try:
        safe_id = validate_k8s_identifier(incident_id, "incident_id")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    incident = get_store().get(safe_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"Incident {safe_id} not found")

    return _run_post_merge_verification(
        safe_id,
        incident.namespace or "production",
        incident.deployment or "checkout-service",
        simulate_regression=simulate_regression,
    )


@app.post("/api/v1/incidents/{incident_id}/rollback")
def rollback_incident_pr(incident_id: str, request: Request) -> dict:
    """Create a GitHub rollback PR reverting the target manifest to rollback_commit_sha."""
    _verify_agent_api_key(request)
    try:
        safe_id = validate_k8s_identifier(incident_id, "incident_id")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    store = get_store()
    incident = store.get(safe_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"Incident {safe_id} not found")
    if incident.status in ("failed", "ignored", "deduplicated") or incident.remediation is None:
        raise HTTPException(
            status_code=409,
            detail=f"Incident {safe_id} has no eligible remediation to roll back",
        )
    if incident.rollback_pr_url:
        raise HTTPException(
            status_code=409,
            detail=f"Rollback PR already opened for incident {safe_id}",
        )

    rb_result = create_rollback_pr(
        incident_id=safe_id,
        target_file=incident.remediation.target_file,
        rollback_commit_sha=incident.remediation.rollback_commit_sha,
        dry_run=incident.dry_run,
    )
    if not rb_result.get("success"):
        raise HTTPException(
            status_code=400,
            detail=_redact_secrets(str(rb_result.get("error", "Rollback failed"))),
        )

    store.update_lifecycle(safe_id, rollback_pr_url=rb_result.get("rollback_pr_url"))
    event_bus.publish_sync("rollback_pr_created", safe_id, rb_result)
    notify_incident_event(
        title="GitOps Rollback PR Opened",
        incident_id=safe_id,
        target=f"{incident.namespace or 'production'}/{incident.deployment or 'checkout-service'}",
        status="rollback_pr_opened",
        summary=str(rb_result.get("message", "")),
        pr_url=rb_result.get("rollback_pr_url"),
    )
    return rb_result


@app.post("/api/v1/incidents/{incident_id}/chat", response_model=IncidentChatResponse)
def chat_about_incident(
    incident_id: str, body: IncidentChatRequest, request: Request
) -> IncidentChatResponse:
    """Ask a read-only follow-up SRE question grounded in an existing incident."""
    _verify_agent_api_key(request)
    try:
        safe_id = validate_k8s_identifier(incident_id, "incident_id")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    incident = get_store().get(safe_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"Incident {safe_id} not found")

    try:
        reply = get_orchestrator().ask_followup(incident, body.question)
    except Exception as exc:
        logger.exception("Follow-up chat failed for %s", safe_id)
        raise HTTPException(status_code=502, detail=_redact_secrets(str(exc))) from exc

    reply["answer"] = _redact_secrets(str(reply.get("answer", "")))
    return IncidentChatResponse(**reply)


@app.get("/api/v1/incidents/{incident_id}", response_model=PipelineResult)
def get_incident(incident_id: str, request: Request) -> PipelineResult:
    """Return a single persisted incident by ID."""
    _verify_agent_api_key(request)
    try:
        safe_id = validate_k8s_identifier(incident_id, "incident_id")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    incident = get_store().get(safe_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"Incident {safe_id} not found")
    return incident


@app.get("/api/v1/incidents", response_model=list[PipelineResult])
def list_incidents(request: Request) -> list[PipelineResult]:
    """Return persisted incidents (most recent first)."""
    _verify_agent_api_key(request)
    return get_store().list_recent(limit=200)
