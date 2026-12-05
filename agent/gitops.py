"""GitOps YAML validator and GitHub Pull Request engine.

Never runs `kubectl apply` or `kubectl patch`. All fixes go through validated
YAML patches and GitHub Pull Requests for ArgoCD reconciliation.
"""

import base64
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

import httpx

from agent.config import get_settings
from agent.policy import evaluate_k8s_policy, validate_target_path
from agent.schemas import PolicyReport, RemediationPlan, validate_k8s_identifier

logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent
_PR_URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)/?$")
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _read_existing_manifest(target_file: str) -> str:
    """Safely read existing k8s manifest from disk for baseline blast-radius comparison."""
    ok, _, clean_path = validate_target_path(target_file)
    if not ok:
        return ""
    candidate = (REPO_ROOT / clean_path).resolve()
    if candidate.exists() and candidate.is_file():
        return candidate.read_text(encoding="utf-8")
    return ""


def validate_yaml_patch(
    yaml_patch: str, target_file: str, before_yaml: str | None = None
) -> tuple[bool, str]:
    """Validate target_file safety, YAML syntax, security context, and resource bounds."""
    baseline = _read_existing_manifest(target_file) if before_yaml is None else before_yaml
    report = evaluate_k8s_policy(yaml_patch, target_file, before_yaml=baseline)
    if not report.passed:
        return False, "; ".join(report.violations)
    return True, "Valid Kubernetes YAML (policy checks passed)"


def validate_yaml_patch_report(
    yaml_patch: str, target_file: str, before_yaml: str | None = None
) -> PolicyReport:
    """Return full structured PolicyReport for a candidate Kubernetes YAML patch."""
    baseline = _read_existing_manifest(target_file) if before_yaml is None else before_yaml
    return evaluate_k8s_policy(yaml_patch, target_file, before_yaml=baseline)


def create_gitops_pr(
    plan: RemediationPlan,
    incident_id: str,
    dry_run: bool | None = None,
    before_yaml: str | None = None,
) -> dict[str, Any]:
    """Validate YAML patch against policy guardrails and open a GitHub PR (or simulate in DRY_RUN)."""
    settings = get_settings()
    is_dry_run = settings.dry_run if dry_run is None else dry_run

    report = validate_yaml_patch_report(plan.yaml_patch, plan.target_file, before_yaml=before_yaml)
    if not report.passed:
        return {
            "success": False,
            "error": "; ".join(report.violations),
            "policy_report": report.model_dump(),
            "dry_run": is_dry_run,
            "pr_url": None,
            "branch": None,
        }

    _, _, clean_target = validate_target_path(plan.target_file)
    branch_name = f"gitops-fix/{incident_id.lower()}"
    if is_dry_run or not settings.github_token:
        return {
            "success": True,
            "dry_run": True,
            "validation": "Valid Kubernetes YAML (policy checks passed)",
            "policy_report": report.model_dump(),
            "branch": branch_name,
            "pr_url": f"https://github.com/{settings.github_repo}/pull/dry-run-{incident_id}",
            "title": f"[GitOps Auto-Heal] {plan.action_type} for {clean_target} ({incident_id})",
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
            f"{base_api}/contents/{clean_target}",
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

        put_resp = client.put(f"{base_api}/contents/{clean_target}", json=commit_payload)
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
        "validation": "Valid Kubernetes YAML (policy checks passed)",
        "policy_report": report.model_dump(),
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

    # Validate PR URL strictly matches https://github.com/<configured-repo>/pull/<number>
    match = _PR_URL_RE.match(pr_url.strip())
    if not match or match.group(1).lower() != settings.github_repo.lower():
        return {
            "success": False,
            "merged": False,
            "error": f"Blocked unsafe PR URL '{pr_url}': does not match repo '{settings.github_repo}'",
        }
    pr_number = int(match.group(2))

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


def _read_manifest_at_sha(clean_target: str, safe_sha: str) -> str:
    """Safely read a repository manifest at a specific Git SHA (read-only)."""
    proc = subprocess.run(
        ["git", "show", f"{safe_sha}:{clean_target}"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout
    return ""


def create_rollback_pr(
    incident_id: str,
    target_file: str,
    rollback_commit_sha: str,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """Open a GitHub Pull Request reverting target_file back to rollback_commit_sha."""
    settings = get_settings()
    is_dry_run = settings.dry_run if dry_run is None else dry_run

    try:
        safe_id = validate_k8s_identifier(incident_id, "incident_id")
    except ValueError as exc:
        return {"success": False, "error": str(exc), "rollback_pr_url": None, "rollback_branch": None}

    ok_path, path_msg, clean_target = validate_target_path(target_file)
    if not ok_path:
        return {"success": False, "error": path_msg, "rollback_pr_url": None, "rollback_branch": None}

    clean_sha = rollback_commit_sha.strip()
    if not _GIT_SHA_RE.match(clean_sha):
        return {
            "success": False,
            "error": f"Invalid rollback_commit_sha '{rollback_commit_sha}': must be 7-40 hex chars",
            "rollback_pr_url": None,
            "rollback_branch": None,
        }

    branch_name = f"gitops-rollback/{safe_id.lower()}"
    rollback_yaml = _read_manifest_at_sha(clean_target, clean_sha)

    if is_dry_run or not settings.github_token:
        if not rollback_yaml:
            rollback_yaml = _read_existing_manifest(clean_target)
        if rollback_yaml:
            report = evaluate_k8s_policy(rollback_yaml, clean_target, before_yaml="")
            if not report.passed:
                return {
                    "success": False,
                    "error": "; ".join(report.violations),
                    "rollback_pr_url": None,
                    "rollback_branch": None,
                }
        return {
            "success": True,
            "dry_run": True,
            "incident_id": safe_id,
            "target_sha": clean_sha,
            "rollback_branch": branch_name,
            "rollback_pr_url": f"https://github.com/{settings.github_repo}/pull/dry-run-rollback-{safe_id}",
            "message": f"Dry-run rollback PR validated against commit {clean_sha}.",
        }

    headers = {
        "Authorization": f"Bearer {settings.github_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    base_api = f"https://api.github.com/repos/{settings.github_repo}"

    with httpx.Client(timeout=15.0, headers=headers) as client:
        if not rollback_yaml:
            hist_resp = client.get(f"{base_api}/contents/{clean_target}", params={"ref": clean_sha})
            hist_resp.raise_for_status()
            encoded = hist_resp.json().get("content", "")
            rollback_yaml = base64.b64decode(encoded).decode("utf-8")

        report = evaluate_k8s_policy(rollback_yaml, clean_target, before_yaml="")
        if not report.passed:
            return {
                "success": False,
                "error": "; ".join(report.violations),
                "rollback_pr_url": None,
                "rollback_branch": None,
            }

        ref_resp = client.get(f"{base_api}/git/ref/heads/{settings.github_base_branch}")
        ref_resp.raise_for_status()
        base_sha = ref_resp.json()["object"]["sha"]

        create_ref = client.post(
            f"{base_api}/git/refs",
            json={"ref": f"refs/heads/{branch_name}", "sha": base_sha},
        )
        if create_ref.status_code not in (200, 201, 422):
            create_ref.raise_for_status()

        file_resp = client.get(f"{base_api}/contents/{clean_target}", params={"ref": branch_name})
        file_sha = file_resp.json().get("sha") if file_resp.status_code == 200 else None

        commit_payload: dict[str, Any] = {
            "message": f"revert(k8s): rollback {clean_target} to {clean_sha} ({safe_id})",
            "content": base64.b64encode(rollback_yaml.encode("utf-8")).decode("utf-8"),
            "branch": branch_name,
        }
        if file_sha:
            commit_payload["sha"] = file_sha

        put_resp = client.put(f"{base_api}/contents/{clean_target}", json=commit_payload)
        put_resp.raise_for_status()

        pr_resp = client.post(
            f"{base_api}/pulls",
            json={
                "title": f"[GitOps Rollback] Revert {clean_target} to {clean_sha} ({safe_id})",
                "head": branch_name,
                "base": settings.github_base_branch,
                "body": (
                    f"### Automated SRE Rollback\n"
                    f"- **Incident:** `{safe_id}`\n"
                    f"- **Target File:** `{clean_target}`\n"
                    f"- **Reverting To Commit:** `{clean_sha}`\n"
                ),
            },
        )
        pr_resp.raise_for_status()
        pr_data = pr_resp.json()

    return {
        "success": True,
        "dry_run": False,
        "incident_id": safe_id,
        "target_sha": clean_sha,
        "rollback_branch": branch_name,
        "rollback_pr_url": pr_data.get("html_url"),
        "message": f"Rollback PR opened to revert {clean_target} to {clean_sha}.",
    }

