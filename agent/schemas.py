"""Pydantic v2 schemas for the GitOps Self-Healing Cluster Assistant."""

import re
from typing import Any, Literal
from pydantic import BaseModel, Field, field_validator

_K8S_IDENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")


def validate_k8s_identifier(value: str, field_name: str) -> str:
    """Reject empty, oversized, or path/shell-injection characters in K8s identifiers."""
    cleaned = value.strip()
    if not _K8S_IDENT_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid {field_name}: must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{{0,127}}$")
    return cleaned


class AlertPayload(BaseModel):
    """Incoming Alertmanager webhook payload."""

    incident_id: str = Field(..., description="Unique incident identifier")
    namespace: str = Field(..., description="Kubernetes namespace")
    pod_name: str = Field(..., description="Failing pod name")
    deployment: str = Field(..., description="Target Kubernetes Deployment name")
    alert_name: str = Field(..., description="Prometheus alert name, e.g. PodOOMKilled")
    severity: str = Field(..., description="Alert severity: critical, warning, info")
    timestamp: str = Field(..., description="ISO-8601 alert timestamp")
    grafana_snapshot_b64: str | None = Field(
        default=None,
        description="Optional base64-encoded PNG of the Grafana memory/CPU dashboard",
    )
    summary: str | None = Field(default=None, description="Optional alert summary text")

    @field_validator("incident_id", "namespace", "pod_name", "deployment", "alert_name")
    @classmethod
    def _check_k8s_identifiers(cls, value: str, info: Any) -> str:
        return validate_k8s_identifier(value, info.field_name)


class TriageResult(BaseModel):
    """Step 1 structured output from gemini-3.5-flash-lite."""

    should_escalate: bool = Field(..., description="True if alert requires deep RCA")
    priority: Literal["P1", "P2", "P3", "IGNORE"] = Field(
        ..., description="Assigned incident priority"
    )
    category: str = Field(..., description="Incident category, e.g. OOMKilled, CrashLoop")
    reason: str = Field(..., description="Concise justification for triage decision")


class RemediationPlan(BaseModel):
    """Step 3 structured output from gemini-4-hydrogen."""

    root_cause: str = Field(..., description="Detailed root cause analysis")
    confidence_score: float = Field(
        ..., ge=0.0, le=1.0, description="Confidence score between 0.0 and 1.0"
    )
    action_type: Literal[
        "update_memory_limit",
        "rollback_deployment",
        "scale_replicas",
        "no_action",
    ] = Field(..., description="Remediation action category")
    target_file: str = Field(
        ..., description="Repository path to the Kubernetes manifest to patch"
    )
    yaml_patch: str = Field(
        ..., description="Valid Kubernetes YAML manifest or strategic merge patch"
    )
    risk_level: Literal["low", "medium", "high"] = Field(
        ..., description="Operational risk of applying this change"
    )
    rollback_commit_sha: str = Field(
        ..., description="Git commit SHA to revert to if remediation causes regression"
    )


class ToolCallRecord(BaseModel):
    """Telemetry record for a read-only tool call executed during investigation."""

    tool_name: str
    arguments: dict[str, Any]
    result_preview: str


class PolicyReport(BaseModel):
    """Structured result from Kubernetes security and blast-radius policy guardrails."""

    passed: bool
    checked_rules: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class AlertmanagerAlert(BaseModel):
    """Single alert item inside a standard Prometheus Alertmanager webhook."""

    status: Literal["firing", "resolved"] = "firing"
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str = ""
    endsAt: str = ""
    generatorURL: str = ""
    fingerprint: str = ""


class AlertmanagerWebhookPayload(BaseModel):
    """Standard Prometheus Alertmanager v4 webhook payload."""

    version: str = "4"
    groupKey: str = ""
    status: Literal["firing", "resolved"] = "firing"
    receiver: str = ""
    groupLabels: dict[str, str] = Field(default_factory=dict)
    commonLabels: dict[str, str] = Field(default_factory=dict)
    commonAnnotations: dict[str, str] = Field(default_factory=dict)
    externalURL: str = ""
    alerts: list[AlertmanagerAlert] = Field(default_factory=list, max_length=20)


class AlertmanagerWebhookResponse(BaseModel):
    """Response returned by POST /api/v1/webhooks/alertmanager."""

    received: int
    processed: int
    ignored_resolved: int
    results: list["PipelineResult"] = Field(default_factory=list)


class PipelineResult(BaseModel):
    """Full end-to-end response from POST /api/v1/alerts."""

    incident_id: str
    status: Literal["ignored", "remediated_pr_opened", "dry_run_validated", "failed"]
    triage: TriageResult
    investigation_summary: str = ""
    thinking_summaries: list[str] = Field(default_factory=list)
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    remediation: RemediationPlan | None = None
    policy_report: PolicyReport | None = None
    pr_url: str | None = None
    pr_branch: str | None = None
    dry_run: bool = True
    telemetry: dict[str, Any] = Field(default_factory=dict)
