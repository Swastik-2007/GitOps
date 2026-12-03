"""FastAPI entrypoint for the GitOps Self-Healing Cluster Assistant."""

import logging
from fastapi import FastAPI

from agent.orchestrator import GitOpsOrchestrator
from agent.schemas import AlertPayload, PipelineResult

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("gitops-agent")

app = FastAPI(
    title="GitOps Self-Healing Cluster Assistant",
    version="1.0.0",
    description="Gemini Interactions API multi-agent SRE orchestrator",
)

_incidents: list[PipelineResult] = []


def get_orchestrator() -> GitOpsOrchestrator:
    """Dependency provider for GitOpsOrchestrator (overridable in tests)."""
    return GitOpsOrchestrator()


@app.get("/health")
def health() -> dict[str, str]:
    """Service health check."""
    return {"status": "healthy", "service": "gitops-self-healing-agent"}


@app.post("/api/v1/alerts", response_model=PipelineResult)
def receive_alert(alert: AlertPayload) -> PipelineResult:
    """Receive Alertmanager webhook JSON and execute the 4-step Gemini workflow."""
    orchestrator = get_orchestrator()
    result = orchestrator.run(alert)
    _incidents.insert(0, result)
    return result


@app.get("/api/v1/incidents", response_model=list[PipelineResult])
def list_incidents() -> list[PipelineResult]:
    """Return processed incidents (most recent first)."""
    return _incidents
