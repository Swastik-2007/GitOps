"""GitOps YAML validator and GitHub Pull Request engine.

Never runs `kubectl apply` or `kubectl patch`. All fixes go through validated
YAML patches and GitHub Pull Requests for ArgoCD reconciliation.
"""

import base64
import logging
from pathlib import Path
from typing import Any

import httpx
import yaml

from agent.config import get_settings
from agent.schemas import RemediationPlan

logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent


def validate_yaml_patch(yaml_patch: str, target_file: str) -> tuple[bool, str]:
    """Validate that target_file is safely inside k8s/ and yaml_patch is valid YAML."""
    clean_path = target_file.lstrip("/").replace("\\", "/")
    if ".." in clean_path or not clean_path.startswith("k8s/"):
        return False, f"Unsafe target_file '{target_file}': must be inside k8s/"

    try:
        parsed = yaml.safe_load(yaml_patch)
    except yaml.YAMLError as exc:
        return False, f"Invalid YAML syntax: {exc}"

    if not isinstance(parsed, dict):
        return False, "YAML patch must deserialize to a mapping/object"

    return True, "Valid Kubernetes YAML"


def create_gitops_pr(plan: RemediationPlan, incident_id: str, dry_run: bool | None = None) -> dict[str, Any]:
    """Validate YAML patch and open a GitHub PR (or simulate in DRY_RUN mode)."""
    settings = get_settings()
    is_dry_run = settings.dry_run if dry_run is None else dry_run

    valid, msg = validate_yaml_patch(plan.yaml_patch, plan.target_file)
    if not valid:
        return {
            "success": False,
            "error": msg,
            "dry_run": is_dry_run,
            "pr_url": None,
            "branch": None,
        }

    branch_name = f"gitops-fix/{incident_id.lower()}"
    if is_dry_run or not settings.github_token:
        return {
            "success": True,
            "dry_run": True,
            "validation": msg,
            "branch": branch_name,
            "pr_url": f"https://github.com/{settings.github_repo}/pull/dry-run-{incident_id}",
            "title": f"[GitOps Auto-Heal] {plan.action_type} for {plan.target_file} ({incident_id})",
        }

    # Live GitHub REST API PR creation
    headers = {
        "Authorization": f"Bearer {settings.github_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    base_api = f"https://api.github.com/repos/{settings.github_repo}"

    with httpx.Client(timeout=15.0, headers=headers) as client:
        ref_resp = client.get(f"{base_api}/git/ref/heads/{settings.github_base_branch}")
        ref_resp.raise_for_status()
        base_sha = ref_resp.json()["object"]["sha"]

        create_ref = client.post(
            f"{base_api}/git/refs",
            json={"ref": f"refs/heads/{branch_name}", "sha": base_sha},
        )
        if create_ref.status_code not in (200, 201, 422):
            create_ref.raise_for_status()

        file_resp = client.get(
            f"{base_api}/contents/{plan.target_file}",
            params={"ref": branch_name},
        )
        file_sha = file_resp.json().get("sha") if file_resp.status_code == 200 else None

        commit_payload: dict[str, Any] = {
            "message": f"fix(k8s): {plan.action_type} ({incident_id})",
            "content": base64.b64encode(plan.yaml_patch.encode("utf-8")).decode("utf-8"),
            "branch": branch_name,
        }
        if file_sha:
            commit_payload["sha"] = file_sha

        put_resp = client.put(f"{base_api}/contents/{plan.target_file}", json=commit_payload)
        put_resp.raise_for_status()

        pr_resp = client.post(
            f"{base_api}/pulls",
            json={
                "title": f"[GitOps Auto-Heal] {plan.action_type} ({incident_id})",
                "head": branch_name,
                "base": settings.github_base_branch,
                "body": (
                    f"### Automated SRE Remediation\n"
                    f"- **Incident:** `{incident_id}`\n"
                    f"- **Root Cause:** {plan.root_cause}\n"
                    f"- **Confidence:** {plan.confidence_score:.0%}\n"
                    f"- **Risk Level:** `{plan.risk_level}`\n"
                    f"- **Rollback SHA:** `{plan.rollback_commit_sha}`\n"
                ),
            },
        )
        pr_resp.raise_for_status()
        pr_data = pr_resp.json()

    return {
        "success": True,
        "dry_run": False,
        "validation": msg,
        "branch": branch_name,
        "pr_url": pr_data.get("html_url"),
        "title": pr_data.get("title"),
    }


def approve_and_merge_pr(
    incident_id: str,
    pr_branch: str | None,
    pr_url: str | None,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """Approve and merge a GitOps PR (simulated cleanly when DRY_RUN=true)."""
    settings = get_settings()
    is_dry_run = settings.dry_run if dry_run is None else dry_run

    if is_dry_run or not settings.github_token or not pr_url or "dry-run" in pr_url:
        return {
            "success": True,
            "dry_run": True,
            "merged": True,
            "incident_id": incident_id,
            "branch": pr_branch,
            "pr_url": pr_url,
            "message": "Dry-run PR approved & merged; ArgoCD self-heal sync simulated.",
        }

    # Extract PR number from GitHub HTML URL (.../pull/<number>)
    try:
        pr_number = int(pr_url.rstrip("/").split("/")[-1])
    except ValueError as exc:
        return {"success": False, "merged": False, "error": f"Invalid PR URL '{pr_url}': {exc}"}

    headers = {
        "Authorization": f"Bearer {settings.github_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    merge_url = f"https://api.github.com/repos/{settings.github_repo}/pulls/{pr_number}/merge"
    with httpx.Client(timeout=15.0, headers=headers) as client:
        resp = client.put(
            merge_url,
            json={
                "commit_title": f"Merge GitOps auto-heal for {incident_id}",
                "merge_method": "squash",
            },
        )
        resp.raise_for_status()
        merge_data = resp.json()

    return {
        "success": True,
        "dry_run": False,
        "merged": bool(merge_data.get("merged", True)),
        "sha": merge_data.get("sha"),
        "incident_id": incident_id,
        "branch": pr_branch,
        "pr_url": pr_url,
        "message": merge_data.get("message", "Pull Request merged"),
    }

