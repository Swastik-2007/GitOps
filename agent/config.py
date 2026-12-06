"""Configuration management loaded from .env."""

import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    """Application settings loaded from environment variables."""

    gemini_api_key: str
    github_token: str
    github_repo: str
    github_base_branch: str
    grafana_url: str
    grafana_api_key: str
    dry_run: bool
    k8s_mock_mode: bool
    alertmanager_webhook_secret: str = ""
    agent_api_key: str = ""
    incident_db_path: str = "data/incidents.db"
    dedup_cooldown_seconds: int = 300
    slack_webhook_url: str = ""
    discord_webhook_url: str = ""
    triage_model: str = "gemini-3.5-flash-lite"
    reasoning_model: str = "gemini-4-hydrogen"
    fallback_model: str = "gemini-3.5-flash-lite"


def _safe_int_env(name: str, default: int) -> int:
    """Parse a non-negative integer env var safely, falling back on blank/invalid values."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def get_settings() -> Settings:
    """Return current settings from environment."""
    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
        github_token=os.getenv("GITHUB_TOKEN", ""),
        github_repo=os.getenv("GITHUB_REPO", "example-org/gitops-cluster"),
        github_base_branch=os.getenv("GITHUB_BASE_BRANCH", "main"),
        grafana_url=os.getenv("GRAFANA_URL", "http://localhost:3000"),
        grafana_api_key=os.getenv("GRAFANA_API_KEY", ""),
        dry_run=os.getenv("DRY_RUN", "true").lower() == "true",
        k8s_mock_mode=os.getenv("K8S_MOCK_MODE", "true").lower() == "true",
        alertmanager_webhook_secret=os.getenv("ALERTMANAGER_WEBHOOK_SECRET", ""),
        agent_api_key=os.getenv("AGENT_API_KEY", ""),
        incident_db_path=os.getenv("INCIDENT_DB_PATH", "data/incidents.db"),
        dedup_cooldown_seconds=_safe_int_env("DEDUP_COOLDOWN_SECONDS", 300),
        slack_webhook_url=os.getenv("SLACK_WEBHOOK_URL", ""),
        discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", ""),
        triage_model=os.getenv("TRIAGE_MODEL", "gemini-3.5-flash-lite"),
        reasoning_model=os.getenv("REASONING_MODEL", "gemini-4-hydrogen"),
        fallback_model=os.getenv("FALLBACK_MODEL", "gemini-3.5-flash-lite"),
    )
