"""Kubernetes deployment helper wrapping kubectl with Lens kubeconfig support."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any

from config_loader import get_k8s_cluster, load_config

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

WORKLOAD_KINDS = ("statefulset", "deployment", "daemonset")


def build_base_cmd(cluster_cfg: dict[str, Any], namespace: str) -> list[str]:
    """Build base kubectl command with kubeconfig, context, and namespace."""
    cmd = ["kubectl"]
    if cluster_cfg.get("kubeconfig"):
        cmd.extend(["--kubeconfig", cluster_cfg["kubeconfig"]])
    if cluster_cfg.get("context"):
        cmd.extend(["--context", cluster_cfg["context"]])
    if namespace:
        cmd.extend(["-n", namespace])
    return cmd


def run_kubectl(
    args: list[str], timeout: int = 60, use_proxy: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run kubectl with UTF-8 decoding, bypassing system proxy env vars by default."""
    env = os.environ.copy()
    if not use_proxy:
        for var in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "http_proxy",
            "https_proxy",
            "ALL_PROXY",
            "all_proxy",
        ):
            env.pop(var, None)
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )


def find_workload(
    base_cmd: list[str], name: str, kind: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Locate workload JSON by explicit kind or probing statefulset/deployment/daemonset."""
    kinds_to_try = [kind.lower()] if kind else list(WORKLOAD_KINDS)
    errors: list[str] = []
    for k in kinds_to_try:
        res = run_kubectl(base_cmd + ["get", k, name, "-o", "json"], timeout=30)
        if res.returncode == 0:
            return k, json.loads(res.stdout)
        errors.append(f"{k}: {res.stderr.strip()}")
    raise RuntimeError(
        f"Workload '{name}' not found ({'; '.join(errors)})"
    )


def get_matching_pods(base_cmd: list[str], workload_json: dict[str, Any], name: str) -> list[dict[str, Any]]:
    """Fetch pods matching the workload selector or name prefix."""
    selector_labels = (
        workload_json.get("spec", {}).get("selector", {}).get("matchLabels", {})
    )
    cmd = base_cmd + ["get", "pods", "-o", "json"]
    if selector_labels:
        sel = ",".join(f"{k}={v}" for k, v in selector_labels.items())
        cmd.extend(["-l", sel])
    res = run_kubectl(cmd, timeout=30)
    if res.returncode != 0:
        return []
    items = json.loads(res.stdout).get("items", [])
    pods: list[dict[str, Any]] = []
    for p in items:
        pod_name = p.get("metadata", {}).get("name", "")
        if not selector_labels and not pod_name.startswith(name):
            continue
        statuses = p.get("status", {}).get("containerStatuses", [])
        ready = bool(statuses) and all(s.get("ready", False) for s in statuses)
        restarts = sum(s.get("restartCount", 0) for s in statuses)
        pods.append(
            {
                "name": pod_name,
                "phase": p.get("status", {}).get("phase"),
                "ready": ready,
                "restarts": restarts,
                "node": p.get("spec", {}).get("nodeName"),
            }
        )
    return pods


def inspect_workload(
    cluster_cfg: dict[str, Any],
    namespace: str,
    service: str,
    kind: str | None = None,
) -> dict[str, Any]:
    """Inspect a K8s workload's kind, containers, images, and pods."""
    base_cmd = build_base_cmd(cluster_cfg, namespace)
    resolved_kind, w_json = find_workload(base_cmd, service, kind)
    containers = [
        {"name": c.get("name"), "image": c.get("image")}
        for c in w_json.get("spec", {})
        .get("template", {})
        .get("spec", {})
        .get("containers", [])
    ]
    status = w_json.get("status", {})
    pods = get_matching_pods(base_cmd, w_json, service)
    return {
        "kind": resolved_kind,
        "name": w_json.get("metadata", {}).get("name", service),
        "namespace": namespace,
        "replicas": w_json.get("spec", {}).get("replicas"),
        "ready_replicas": status.get("readyReplicas", 0),
        "updated_replicas": status.get("updatedReplicas", 0),
        "containers": containers,
        "pods": pods,
    }


def collect_diagnostics(
    base_cmd: list[str], kind: str, name: str, pods: list[dict[str, Any]]
) -> dict[str, Any]:
    """Gather describe tail and unready pod logs for troubleshooting."""
    desc = run_kubectl(base_cmd + ["describe", kind, name], timeout=30)
    diag: dict[str, Any] = {
        "describe_tail": "\n".join(desc.stdout.splitlines()[-35:]),
        "pod_logs": {},
    }
    for p in pods:
        if not p.get("ready"):
            log_res = run_kubectl(
                base_cmd + ["logs", p["name"], "--tail=40"], timeout=30
            )
            diag["pod_logs"][p["name"]] = (
                log_res.stdout or log_res.stderr
            ).strip()
    return diag


def deploy_workload(
    cluster_cfg: dict[str, Any],
    namespace: str,
    service: str,
    image: str,
    kind: str | None = None,
    container: str | None = None,
    timeout: int = 300,
    auto_rollback: bool = False,
) -> tuple[dict[str, Any], int]:
    """Update workload image via kubectl set image and verify rollout status."""
    base_cmd = build_base_cmd(cluster_cfg, namespace)
    info = inspect_workload(cluster_cfg, namespace, service, kind)
    resolved_kind = info["kind"]
    containers = info["containers"]

    if not container:
        if len(containers) == 1:
            container = containers[0]["name"]
        else:
            names = [c["name"] for c in containers]
            raise ValueError(
                f"Multiple containers found ({names}); specify --container explicitly."
            )

    prev_image = next(
        (c["image"] for c in containers if c["name"] == container), None
    )

    set_res = run_kubectl(
        base_cmd
        + ["set", "image", f"{resolved_kind}/{service}", f"{container}={image}"],
        timeout=30,
    )
    if set_res.returncode != 0:
        raise RuntimeError(f"kubectl set image failed: {set_res.stderr.strip()}")

    rollout_res = run_kubectl(
        base_cmd
        + [
            "rollout",
            "status",
            f"{resolved_kind}/{service}",
            f"--timeout={timeout}s",
        ],
        timeout=timeout + 30,
    )

    after_info = inspect_workload(cluster_cfg, namespace, service, resolved_kind)
    result: dict[str, Any] = {
        "status": "SUCCESS" if rollout_res.returncode == 0 else "FAILED",
        "kind": resolved_kind,
        "name": service,
        "namespace": namespace,
        "container": container,
        "previous_image": prev_image,
        "new_image": image,
        "rollout_output": (rollout_res.stdout or rollout_res.stderr).strip(),
        "pods": after_info["pods"],
    }

    if rollout_res.returncode != 0:
        result["diagnostics"] = collect_diagnostics(
            base_cmd, resolved_kind, service, after_info["pods"]
        )
        if auto_rollback:
            undo_res = run_kubectl(
                base_cmd + ["rollout", "undo", f"{resolved_kind}/{service}"],
                timeout=60,
            )
            result["auto_rollback"] = {
                "executed": undo_res.returncode == 0,
                "output": (undo_res.stdout or undo_res.stderr).strip(),
            }
        else:
            result["rollback_hint"] = (
                f"python k8s_deploy.py rollback --cluster <alias> -n {namespace} "
                f"--service {service} --kind {resolved_kind}"
            )
        return result, 1

    return result, 0


def rollback_workload(
    cluster_cfg: dict[str, Any],
    namespace: str,
    service: str,
    kind: str | None = None,
    timeout: int = 300,
) -> tuple[dict[str, Any], int]:
    """Rollback a K8s workload to its previous revision."""
    base_cmd = build_base_cmd(cluster_cfg, namespace)
    resolved_kind, _ = find_workload(base_cmd, service, kind)
    undo_res = run_kubectl(
        base_cmd + ["rollout", "undo", f"{resolved_kind}/{service}"], timeout=60
    )
    if undo_res.returncode != 0:
        raise RuntimeError(f"kubectl rollout undo failed: {undo_res.stderr.strip()}")

    rollout_res = run_kubectl(
        base_cmd
        + [
            "rollout",
            "status",
            f"{resolved_kind}/{service}",
            f"--timeout={timeout}s",
        ],
        timeout=timeout + 30,
    )
    after_info = inspect_workload(cluster_cfg, namespace, service, resolved_kind)
    return {
        "status": "ROLLED_BACK" if rollout_res.returncode == 0 else "ROLLBACK_FAILED",
        "kind": resolved_kind,
        "name": service,
        "namespace": namespace,
        "undo_output": undo_res.stdout.strip(),
        "rollout_output": (rollout_res.stdout or rollout_res.stderr).strip(),
        "containers": after_info["containers"],
        "pods": after_info["pods"],
    }, (0 if rollout_res.returncode == 0 else 1)


def main() -> int:
    parser = argparse.ArgumentParser(description="K8s deployment helper via kubectl")
    parser.add_argument("--config", help="Path to config.json")
    sub = parser.add_subparsers(dest="command", required=True)

    p_insp = sub.add_parser("inspect", help="Inspect K8s workload")
    p_insp.add_argument("--cluster", required=True, help="Cluster alias in config.json")
    p_insp.add_argument("--namespace", "-n", help="K8s namespace")
    p_insp.add_argument("--service", required=True, help="Workload name")
    p_insp.add_argument("--kind", help="statefulset|deployment|daemonset")

    p_dep = sub.add_parser("deploy", help="Update workload image")
    p_dep.add_argument("--cluster", required=True, help="Cluster alias in config.json")
    p_dep.add_argument("--namespace", "-n", help="K8s namespace")
    p_dep.add_argument("--service", required=True, help="Workload name")
    p_dep.add_argument("--kind", help="statefulset|deployment|daemonset")
    p_dep.add_argument("--container", help="Container name")
    p_dep.add_argument("--image", required=True, help="Target Docker image")
    p_dep.add_argument("--timeout", type=int, default=300)
    p_dep.add_argument("--auto-rollback", action="store_true")

    p_rb = sub.add_parser("rollback", help="Rollback workload to previous revision")
    p_rb.add_argument("--cluster", required=True, help="Cluster alias in config.json")
    p_rb.add_argument("--namespace", "-n", help="K8s namespace")
    p_rb.add_argument("--service", required=True, help="Workload name")
    p_rb.add_argument("--kind", help="statefulset|deployment|daemonset")
    p_rb.add_argument("--timeout", type=int, default=300)

    args = parser.parse_args()
    cfg = load_config(args.config)
    cluster_cfg = get_k8s_cluster(cfg, args.cluster)
    namespace = args.namespace or cluster_cfg.get("default_namespace", "default")

    if args.command == "inspect":
        data = inspect_workload(cluster_cfg, namespace, args.service, args.kind)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.command == "deploy":
        data, code = deploy_workload(
            cluster_cfg,
            namespace,
            args.service,
            args.image,
            kind=args.kind,
            container=args.container,
            timeout=args.timeout,
            auto_rollback=args.auto_rollback,
        )
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return code

    if args.command == "rollback":
        data, code = rollback_workload(
            cluster_cfg,
            namespace,
            args.service,
            kind=args.kind,
            timeout=args.timeout,
        )
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return code

    return 1


if __name__ == "__main__":
    sys.exit(main())
