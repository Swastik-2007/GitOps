"""FastAPI entrypoint for the GitOps Self-Healing Cluster Assistant."""

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from agent.config import get_settings
from agent.demo_client import DemoGenAIClient
from agent.events import event_bus
from agent.gitops import approve_and_merge_pr
from agent.orchestrator import GitOpsOrchestrator
from agent.schemas import AlertPayload, PipelineResult

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("gitops-agent")

_incidents: list[PipelineResult] = []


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
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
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
        _incidents.insert(0, result)
    except Exception as exc:
        logger.exception("Pipeline execution failed for %s", alert.incident_id)
        event_bus.publish_sync(
            "pipeline_error",
            alert.incident_id,
            {"error": str(exc)},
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


@app.post("/api/v1/alerts", response_model=PipelineResult)
def receive_alert(alert: AlertPayload) -> PipelineResult:
    """Receive Alertmanager webhook JSON and execute the 4-step Gemini workflow."""
    orchestrator = get_orchestrator()
    result = orchestrator.run(alert)
    _incidents.insert(0, result)
    return result


@app.post("/api/v1/simulate-oom")
def simulate_oom(background_tasks: BackgroundTasks) -> dict[str, str]:
    """Trigger a synthetic PodOOMKilled alert into the pipeline asynchronously."""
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
def approve_incident_pr(incident_id: str) -> dict:
    """Approve and merge the GitOps Pull Request for an incident."""
    incident = next((inc for inc in _incidents if inc.incident_id == incident_id), None)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"Incident {incident_id} not found")

    merge_result = approve_and_merge_pr(
        incident_id=incident_id,
        pr_branch=incident.pr_branch,
        pr_url=incident.pr_url,
        dry_run=incident.dry_run,
    )
    if not merge_result.get("success"):
        raise HTTPException(status_code=502, detail=merge_result.get("error", "Merge failed"))

    event_bus.publish_sync("pr_approved", incident_id, merge_result)
    return merge_result


@app.get("/api/v1/incidents", response_model=list[PipelineResult])
def list_incidents() -> list[PipelineResult]:
    """Return processed incidents (most recent first)."""
    return _incidents
