"""Kubernetes security and blast-radius policy guardrails for GitOps YAML patches."""

import re
from pathlib import Path
from typing import Any

import yaml

from agent.schemas import PolicyReport

REPO_ROOT = Path(__file__).resolve().parent.parent

BLOCKED_SENSITIVE_KINDS = frozenset({
    "Secret",
    "Role",
    "ClusterRole",
    "RoleBinding",
    "ClusterRoleBinding",
    "ServiceAccount",
    "MutatingWebhookConfiguration",
    "ValidatingWebhookConfiguration",
    "CustomResourceDefinition",
    "NetworkPolicy",
})

DANGEROUS_CAPABILITIES = frozenset({
    "ALL",
    "SYS_ADMIN",
    "NET_ADMIN",
    "SYS_PTRACE",
    "SYS_MODULE",
    "DAC_OVERRIDE",
    "SETUID",
    "SETGID",
})

MAX_MEMORY_LIMIT_MI = 2048.0
MAX_MEMORY_SCALE_FACTOR = 4.0
MIN_REPLICAS = 1
MAX_REPLICAS = 20
MAX_YAML_PATCH_BYTES = 100_000
MAX_YAML_ALIASES = 10

_MEM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(Ki|Mi|Gi|Ti|K|M|G|T)?\s*$")
_CPU_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(m)?\s*$")


def parse_k8s_memory_mi(value: str | int | float) -> float:
    """Convert a Kubernetes memory quantity (e.g., 128Mi, 1Gi) into MiB."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid boolean memory quantity: {value!r}")
    if isinstance(value, (int, float)):
        if value <= 0:
            raise ValueError(f"Memory quantity must be positive: {value!r}")
        return float(value) / (1024.0 * 1024.0)

    match = _MEM_RE.match(str(value))
    if not match:
        raise ValueError(f"Invalid Kubernetes memory quantity: {value!r}")

    num = float(match.group(1))
    unit = match.group(2) or ""
    if num <= 0:
        raise ValueError(f"Memory quantity must be positive: {value!r}")

    multipliers_mi = {
        "": 1.0 / (1024.0 * 1024.0),
        "Ki": 1.0 / 1024.0,
        "Mi": 1.0,
        "Gi": 1024.0,
        "Ti": 1024.0 * 1024.0,
        "K": 1000.0 / (1024.0 * 1024.0),
        "M": 1_000_000.0 / (1024.0 * 1024.0),
        "G": 1_000_000_000.0 / (1024.0 * 1024.0),
        "T": 1_000_000_000_000.0 / (1024.0 * 1024.0),
    }
    return num * multipliers_mi[unit]


def parse_k8s_cpu_millicores(value: str | int | float) -> float:
    """Convert a Kubernetes CPU quantity (e.g., 100m, 0.5, 2) into millicores."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid boolean CPU quantity: {value!r}")
    if isinstance(value, (int, float)):
        if value <= 0:
            raise ValueError(f"CPU quantity must be positive: {value!r}")
        return float(value) * 1000.0

    match = _CPU_RE.match(str(value))
    if not match:
        raise ValueError(f"Invalid Kubernetes CPU quantity: {value!r}")

    num = float(match.group(1))
    unit = match.group(2)
    if num <= 0:
        raise ValueError(f"CPU quantity must be positive: {value!r}")
    return num if unit == "m" else num * 1000.0


def validate_target_path(target_file: str) -> tuple[bool, str, str]:
    """Validate that target_file is a safe YAML path inside k8s/."""
    if not target_file or "\x00" in target_file or "%" in target_file:
        return False, f"Unsafe target_file '{target_file}': invalid or encoded path", ""

    clean_path = target_file.lstrip("/").replace("\\", "/")
    parts = [p for p in clean_path.split("/") if p]
    if ".." in parts or not clean_path.startswith("k8s/"):
        return False, f"Unsafe target_file '{target_file}': must be inside k8s/", clean_path

    if not (clean_path.endswith(".yaml") or clean_path.endswith(".yml")):
        return False, f"Unsafe target_file '{target_file}': must be a .yaml or .yml file", clean_path

    k8s_root = (REPO_ROOT / "k8s").resolve()
    candidate = (REPO_ROOT / clean_path).resolve()
    try:
        candidate.relative_to(k8s_root)
    except ValueError:
        return False, f"Unsafe target_file '{target_file}': escapes k8s/ root", clean_path

    return True, "Path inside k8s/", clean_path


def _extract_pod_spec(manifest: dict[str, Any]) -> dict[str, Any] | None:
    """Extract PodSpec from Pod or workload manifests (Deployment, StatefulSet, etc.)."""
    kind = manifest.get("kind")
    spec = manifest.get("spec")
    if not isinstance(spec, dict):
        return None
    if kind == "Pod":
        return spec
    template = spec.get("template")
    if isinstance(template, dict):
        pod_spec = template.get("spec")
        if isinstance(pod_spec, dict):
            return pod_spec
    return None


def _check_security_context(
    sec_ctx: Any, scope: str, violations: list[str]
) -> None:
    """Validate a Kubernetes PodSecurityContext or container SecurityContext."""
    if sec_ctx is None:
        return
    if not isinstance(sec_ctx, dict):
        violations.append(f"{scope}.securityContext must be a mapping")
        return

    if sec_ctx.get("privileged") is True:
        violations.append(f"Policy violation: {scope} sets securityContext.privileged=true")
    if sec_ctx.get("allowPrivilegeEscalation") is True:
        violations.append(
            f"Policy violation: {scope} sets securityContext.allowPrivilegeEscalation=true"
        )
    if sec_ctx.get("runAsUser") in (0, "0") and not isinstance(sec_ctx.get("runAsUser"), bool):
        violations.append(f"Policy violation: {scope} sets runAsUser=0 (root)")
    if str(sec_ctx.get("procMount", "")).lower() == "unmasked":
        violations.append(f"Policy violation: {scope} sets procMount=Unmasked")

    caps = sec_ctx.get("capabilities")
    if isinstance(caps, dict):
        added = caps.get("add") or []
        if isinstance(added, list):
            bad_caps = [str(c).upper() for c in added if str(c).upper() in DANGEROUS_CAPABILITIES]
            if bad_caps:
                violations.append(
                    f"Policy violation: {scope} adds dangerous capabilities {bad_caps}"
                )


def _baseline_memory_by_container(before_yaml: str) -> dict[str, float]:
    """Extract existing memory limits (MiB) per container name from baseline YAML."""
    if not before_yaml.strip():
        return {}
    try:
        docs = list(yaml.safe_load_all(before_yaml))
    except yaml.YAMLError:
        return {}
    if len(docs) != 1 or not isinstance(docs[0], dict):
        return {}

    pod_spec = _extract_pod_spec(docs[0])
    if not pod_spec:
        return {}

    limits_map: dict[str, float] = {}
    for container in pod_spec.get("containers") or []:
        if not isinstance(container, dict):
            continue
        name = container.get("name")
        mem_val = (
            container.get("resources", {}).get("limits", {}).get("memory")
            if isinstance(container.get("resources"), dict)
            and isinstance(container.get("resources", {}).get("limits"), dict)
            else None
        )
        if name and mem_val is not None:
            try:
                limits_map[str(name)] = parse_k8s_memory_mi(mem_val)
            except ValueError:
                continue
    return limits_map


def evaluate_k8s_policy(
    yaml_patch: str, target_file: str, before_yaml: str = ""
) -> PolicyReport:
    """Run path, YAML, pod-security, and blast-radius guardrails on a YAML patch."""
    checked_rules = [
        "target_path_safety",
        "yaml_syntax_and_single_doc",
        "k8s_schema_and_kind_guard",
        "pod_security_context_guard",
        "blast_radius_and_resource_bounds",
    ]
    violations: list[str] = []
    warnings: list[str] = []

    path_ok, path_msg, _ = validate_target_path(target_file)
    if not path_ok:
        violations.append(path_msg)
        return PolicyReport(
            passed=False,
            checked_rules=checked_rules,
            violations=violations,
            warnings=warnings,
        )

    if not yaml_patch or not yaml_patch.strip():
        violations.append("Invalid YAML: yaml_patch is empty")
        return PolicyReport(
            passed=False,
            checked_rules=checked_rules,
            violations=violations,
            warnings=warnings,
        )

    if len(yaml_patch.encode("utf-8")) > MAX_YAML_PATCH_BYTES:
        violations.append(
            f"Policy violation: yaml_patch exceeds {MAX_YAML_PATCH_BYTES} byte safety limit"
        )
        return PolicyReport(
            passed=False,
            checked_rules=checked_rules,
            violations=violations,
            warnings=warnings,
        )

    try:
        # Pre-scan event stream before expansion to prevent YAML alias-bomb (Billion Laughs) DoS
        alias_count = sum(
            1 for event in yaml.parse(yaml_patch) if isinstance(event, yaml.AliasEvent)
        )
        if alias_count > MAX_YAML_ALIASES:
            violations.append(
                f"Policy violation: YAML contains {alias_count} aliases (max {MAX_YAML_ALIASES})"
            )
            return PolicyReport(
                passed=False,
                checked_rules=checked_rules,
                violations=violations,
                warnings=warnings,
            )
        docs = list(yaml.safe_load_all(yaml_patch))
    except yaml.YAMLError as exc:
        violations.append(f"Invalid YAML syntax: {exc}")
        return PolicyReport(
            passed=False,
            checked_rules=checked_rules,
            violations=violations,
            warnings=warnings,
        )

    if len(docs) != 1:
        violations.append(
            f"Policy violation: expected single YAML document, got {len(docs)}"
        )
        return PolicyReport(
            passed=False,
            checked_rules=checked_rules,
            violations=violations,
            warnings=warnings,
        )

    manifest = docs[0]
    if not isinstance(manifest, dict):
        violations.append("YAML patch must deserialize to a mapping/object")
        return PolicyReport(
            passed=False,
            checked_rules=checked_rules,
            violations=violations,
            warnings=warnings,
        )

    # Rule 3: Basic Kubernetes manifest structure and blocked sensitive kinds
    api_version = manifest.get("apiVersion")
    kind = manifest.get("kind")
    metadata = manifest.get("metadata")

    if not isinstance(api_version, str) or not api_version.strip():
        violations.append("Schema violation: missing or invalid apiVersion")
    if not isinstance(kind, str) or not kind.strip():
        violations.append("Schema violation: missing or invalid kind")
    if not isinstance(metadata, dict) or not str(metadata.get("name", "")).strip():
        violations.append("Schema violation: missing metadata.name")

    if isinstance(kind, str) and kind in BLOCKED_SENSITIVE_KINDS:
        violations.append(
            f"Policy violation: modifying sensitive Kubernetes kind '{kind}' is prohibited"
        )

    # Rule 4 & 5: Workload PodSpec security + blast-radius bounds
    spec = manifest.get("spec")
    if kind in {"Deployment", "StatefulSet", "ReplicaSet"} and isinstance(spec, dict):
        replicas = spec.get("replicas")
        if replicas is not None:
            if isinstance(replicas, bool) or not isinstance(replicas, int):
                violations.append(f"Policy violation: spec.replicas must be an integer, got {replicas!r}")
            elif replicas < MIN_REPLICAS or replicas > MAX_REPLICAS:
                violations.append(
                    f"Blast-radius violation: spec.replicas={replicas} outside allowed range [{MIN_REPLICAS}, {MAX_REPLICAS}]"
                )

    pod_spec = _extract_pod_spec(manifest)
    if kind in {"Deployment", "StatefulSet", "DaemonSet", "Pod"} and pod_spec is None:
        violations.append(f"Schema violation: {kind} is missing pod template spec")

    if pod_spec is not None:
        for host_flag in ("hostNetwork", "hostPID", "hostIPC"):
            if pod_spec.get(host_flag) is True:
                violations.append(f"Policy violation: PodSpec sets {host_flag}=true")

        for vol in pod_spec.get("volumes") or []:
            if isinstance(vol, dict) and "hostPath" in vol:
                violations.append(
                    f"Policy violation: hostPath volume '{vol.get('name', 'unnamed')}' is prohibited"
                )

        _check_security_context(pod_spec.get("securityContext"), "pod", violations)

        containers = pod_spec.get("containers")
        init_containers = pod_spec.get("initContainers") or []
        ephemeral_containers = pod_spec.get("ephemeralContainers") or []

        if not isinstance(containers, list) or len(containers) == 0:
            violations.append("Schema violation: PodSpec must define at least one container")
        else:
            baseline_mem = _baseline_memory_by_container(before_yaml)
            for idx, container in enumerate(containers):
                if not isinstance(container, dict):
                    violations.append(f"Schema violation: containers[{idx}] must be a mapping")
                    continue
                cname = str(container.get("name") or f"containers[{idx}]")
                _check_security_context(
                    container.get("securityContext"), f"container '{cname}'", violations
                )

                image = str(container.get("image") or "")
                if image.endswith(":latest") or (image and ":" not in image and "@" not in image):
                    warnings.append(
                        f"Container '{cname}' uses unpinned image tag '{image}'"
                    )

                resources = container.get("resources")
                if not isinstance(resources, dict):
                    warnings.append(f"Container '{cname}' omits resources requests/limits")
                    continue

                limits = resources.get("limits") if isinstance(resources.get("limits"), dict) else {}
                requests = (
                    resources.get("requests") if isinstance(resources.get("requests"), dict) else {}
                )

                lim_mem_mi: float | None = None
                req_mem_mi: float | None = None
                if "memory" in limits:
                    try:
                        lim_mem_mi = parse_k8s_memory_mi(limits["memory"])
                        if lim_mem_mi > MAX_MEMORY_LIMIT_MI:
                            violations.append(
                                f"Blast-radius violation: container '{cname}' memory limit "
                                f"{limits['memory']} ({lim_mem_mi:.0f}Mi) exceeds max {MAX_MEMORY_LIMIT_MI:.0f}Mi"
                            )
                        old_mem_mi = baseline_mem.get(cname)
                        if old_mem_mi and lim_mem_mi > old_mem_mi * MAX_MEMORY_SCALE_FACTOR:
                            violations.append(
                                f"Blast-radius violation: container '{cname}' memory limit jump "
                                f"({old_mem_mi:.0f}Mi -> {lim_mem_mi:.0f}Mi) exceeds {MAX_MEMORY_SCALE_FACTOR:.1f}x cap"
                            )
                    except ValueError as exc:
                        violations.append(f"Schema violation in '{cname}': {exc}")

                if "memory" in requests:
                    try:
                        req_mem_mi = parse_k8s_memory_mi(requests["memory"])
                    except ValueError as exc:
                        violations.append(f"Schema violation in '{cname}': {exc}")

                if req_mem_mi is not None and lim_mem_mi is not None and req_mem_mi > lim_mem_mi:
                    violations.append(
                        f"Resource violation: container '{cname}' memory request "
                        f"({requests['memory']}) exceeds limit ({limits['memory']})"
                    )

                lim_cpu_m: float | None = None
                req_cpu_m: float | None = None
                if "cpu" in limits:
                    try:
                        lim_cpu_m = parse_k8s_cpu_millicores(limits["cpu"])
                    except ValueError as exc:
                        violations.append(f"Schema violation in '{cname}': {exc}")
                if "cpu" in requests:
                    try:
                        req_cpu_m = parse_k8s_cpu_millicores(requests["cpu"])
                    except ValueError as exc:
                        violations.append(f"Schema violation in '{cname}': {exc}")

                if req_cpu_m is not None and lim_cpu_m is not None and req_cpu_m > lim_cpu_m:
                    violations.append(
                        f"Resource violation: container '{cname}' CPU request "
                        f"({requests['cpu']}) exceeds limit ({limits['cpu']})"
                    )

            for extra_group, extra_list in (
                ("initContainer", init_containers),
                ("ephemeralContainer", ephemeral_containers),
            ):
                if isinstance(extra_list, list):
                    for idx, container in enumerate(extra_list):
                        if isinstance(container, dict):
                            cname = str(container.get("name") or f"{extra_group}[{idx}]")
                            _check_security_context(
                                container.get("securityContext"),
                                f"{extra_group} '{cname}'",
                                violations,
                            )

    return PolicyReport(
        passed=len(violations) == 0,
        checked_rules=checked_rules,
        violations=violations,
        warnings=warnings,
    )
