"""SSRF-safe Slack and Discord webhook notification dispatcher."""

import logging
import re
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

from agent.config import get_settings
from agent.security import redact_secrets

logger = logging.getLogger(__name__)

_SLACK_HOSTS = frozenset({"hooks.slack.com", "hooks.slack-gov.com"})
_DISCORD_HOSTS = frozenset({"discord.com", "discordapp.com"})
_PING_PATTERN = re.compile(r"(<!(?:everyone|here|channel)>|@(?:everyone|here|channel))", re.IGNORECASE)
_SAFE_HTTPS_URL_RE = re.compile(r"^https://[^\s<>]+$")


def validate_notification_webhook_url(
    url: str, provider: Literal["slack", "discord"]
) -> tuple[bool, str]:
    """Enforce strict HTTPS + official Slack/Discord webhook domain & path allowlists."""
    cleaned = (url or "").strip()
    if not cleaned:
        return False, "Empty webhook URL"

    parsed = urlparse(cleaned)
    if parsed.scheme != "https":
        return False, f"Blocked insecure {provider} webhook scheme '{parsed.scheme}': HTTPS required"
    if parsed.username or parsed.password:
        return False, f"Blocked {provider} webhook URL containing embedded credentials"
    if parsed.port not in (None, 443):
        return False, f"Blocked non-443 port on {provider} webhook URL"

    host = (parsed.hostname or "").lower()
    if provider == "slack":
        if host not in _SLACK_HOSTS or not parsed.path.startswith("/services/"):
            return False, f"Blocked non-Slack webhook destination '{host}'"
        return True, "Valid Slack webhook URL"

    if host not in _DISCORD_HOSTS or not parsed.path.startswith("/api/webhooks/"):
        return False, f"Blocked non-Discord webhook destination '{host}'"
    return True, "Valid Discord webhook URL"


def sanitize_notification_text(text: str, max_len: int = 500) -> str:
    """Redact secrets and neutralize @everyone/@here/<!channel> mention injections."""
    cleaned = redact_secrets(text or "")
    cleaned = _PING_PATTERN.sub(lambda m: m.group(0).replace("@", "[at]").replace("<!", "<[blocked]"), cleaned)
    cleaned = cleaned.replace("\x00", "").strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def _safe_pr_link(pr_url: str | None) -> str | None:
    if pr_url and _SAFE_HTTPS_URL_RE.match(pr_url.strip()):
        return pr_url.strip()
    return None


def build_slack_payload(
    *,
    title: str,
    incident_id: str,
    target: str,
    status: str,
    summary: str,
    pr_url: str | None = None,
) -> dict[str, Any]:
    """Build a compact, escaped Slack webhook payload."""
    safe_title = sanitize_notification_text(title, max_len=160)
    safe_summary = sanitize_notification_text(summary, max_len=600)
    safe_link = _safe_pr_link(pr_url)
    lines = [
        f"*{safe_title}*",
        f"• *Incident:* `{sanitize_notification_text(incident_id, 64)}`",
        f"• *Target:* `{sanitize_notification_text(target, 128)}`",
        f"• *Status:* `{sanitize_notification_text(status, 64)}`",
        f"• *Summary:* {safe_summary}",
    ]
    if safe_link:
        lines.append(f"• *PR:* {safe_link}")
    return {"text": "\n".join(lines)}


def build_discord_payload(
    *,
    title: str,
    incident_id: str,
    target: str,
    status: str,
    summary: str,
    pr_url: str | None = None,
) -> dict[str, Any]:
    """Build a compact Discord embed webhook payload."""
    safe_title = sanitize_notification_text(title, max_len=160)
    safe_summary = sanitize_notification_text(summary, max_len=600)
    safe_link = _safe_pr_link(pr_url)
    color = 0xEF4444 if "fail" in status.lower() or "regress" in status.lower() else 0x38BDF8
    embed: dict[str, Any] = {
        "title": safe_title,
        "color": color,
        "fields": [
            {"name": "Incident", "value": sanitize_notification_text(incident_id, 64), "inline": True},
            {"name": "Target", "value": sanitize_notification_text(target, 128), "inline": True},
            {"name": "Status", "value": sanitize_notification_text(status, 64), "inline": True},
            {"name": "Summary", "value": safe_summary, "inline": False},
        ],
    }
    if safe_link:
        embed["url"] = safe_link
    return {"embeds": [embed]}


def _post_webhook(
    url: str, provider: Literal["slack", "discord"], payload: dict[str, Any]
) -> str:
    if not url or not url.strip():
        return "skipped"
    ok, msg = validate_notification_webhook_url(url, provider)
    if not ok:
        logger.warning("%s", redact_secrets(msg))
        return "blocked"
    try:
        resp = httpx.post(url.strip(), json=payload, timeout=5.0)
        if 200 <= resp.status_code < 300:
            return "sent"
        logger.warning("%s webhook returned HTTP %s", provider, resp.status_code)
        return "error"
    except Exception as exc:
        logger.warning("%s webhook delivery failed: %s", provider, redact_secrets(str(exc)))
        return "error"


def notify_incident_event(
    *,
    title: str,
    incident_id: str,
    target: str,
    status: str,
    summary: str,
    pr_url: str | None = None,
) -> dict[str, str]:
    """Send best-effort Slack and Discord notifications when webhook URLs are configured."""
    settings = get_settings()
    slack_status = _post_webhook(
        settings.slack_webhook_url,
        "slack",
        build_slack_payload(
            title=title,
            incident_id=incident_id,
            target=target,
            status=status,
            summary=summary,
            pr_url=pr_url,
        ),
    )
    discord_status = _post_webhook(
        settings.discord_webhook_url,
        "discord",
        build_discord_payload(
            title=title,
            incident_id=incident_id,
            target=target,
            status=status,
            summary=summary,
            pr_url=pr_url,
        ),
    )
    return {"slack": slack_status, "discord": discord_status}
