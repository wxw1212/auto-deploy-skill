"""Unified orchestrator for Jenkins image build + K8s / Linux SSH deployment."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import jenkins_client
import k8s_deploy
import ssh_deploy
from config_loader import (
    get_jenkins_config,
    get_k8s_cluster,
    get_service_config,
    get_ssh_server,
    load_config,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Unified Jenkins build + K8s/SSH deploy orchestrator"
    )
    parser.add_argument("--config", help="Path to config.json")
    parser.add_argument("--service", required=True, help="Service name in config.json")
    parser.add_argument("--target", help="Target key under service.targets")
    parser.add_argument("--job", help="Override Jenkins job name")
    parser.add_argument("--param", action="append", help="Override Jenkins param KEY=VAL")
    parser.add_argument("--dry-run", action="store_true", help="Inspect only, no mutations")
    parser.add_argument("--only-build", action="store_true", help="Build in Jenkins without deploying")
    parser.add_argument("--skip-build", action="store_true", help="Skip Jenkins build (requires --image)")
    parser.add_argument("--image", help="Existing Docker image to deploy with --skip-build")
    parser.add_argument("--timeout", type=int, help="Jenkins build timeout seconds")
    parser.add_argument("--rollout-timeout", type=int, help="Deploy timeout seconds")
    parser.add_argument("--auto-rollback", action="store_true", help="Auto-rollback on deploy failure")

    args = parser.parse_args()
    if args.skip_build and not args.image:
        raise ValueError("--image is required when --skip-build is set")

    cfg = load_config(args.config)
    svc_cfg = get_service_config(cfg, args.service)
    if not svc_cfg:
        raise KeyError(
            f"Service '{args.service}' not found in config.json. "
            "Add it to config.json or invoke jenkins_client.py / k8s_deploy.py / ssh_deploy.py directly."
        )

    jenkins_alias = svc_cfg.get("jenkins_instance", "default")
    job_name = args.job or svc_cfg["jenkins_job"]
    j_cfg = get_jenkins_config(cfg, jenkins_alias)
    session, base_url = jenkins_client.make_session(j_cfg)

    merged_overrides: dict[str, str] = {
        k: str(v) for k, v in (svc_cfg.get("default_params") or {}).items()
    }
    merged_overrides.update(jenkins_client.parse_kv_params(args.param))

    target_name = args.target or svc_cfg.get("default_target")
    targets = svc_cfg.get("targets") or {}
    target_cfg: dict[str, Any] | None = targets.get(target_name) if target_name else None
    if not args.only_build and not target_cfg:
        raise KeyError(
            f"Target '{target_name}' not found for service '{args.service}'. "
            f"Available: {', '.join(targets.keys()) or '(none)'}"
        )

    if args.dry_run:
        plan: dict[str, Any] = {
            "dry_run": True,
            "service": args.service,
            "jenkins_instance": jenkins_alias,
            "jenkins_job": job_name,
            "param_overrides": merged_overrides,
        }
        if not args.skip_build:
            job_info = jenkins_client.inspect_job(session, base_url, job_name)
            effective_params = {}
            for p in job_info.get("parameters", []):
                pname = p["name"]
                effective_params[pname] = merged_overrides.get(pname, p.get("default"))
            plan["effective_build_params"] = effective_params
            plan["last_successful_build"] = job_info.get("last_successful_build")
        else:
            plan["skip_build"] = True
            plan["image"] = args.image

        if not args.only_build and target_cfg:
            t_type = target_cfg.get("type")
            plan["target_name"] = target_name
            plan["target_type"] = t_type
            if t_type == "k8s":
                c_cfg = get_k8s_cluster(cfg, target_cfg["cluster"])
                ns = target_cfg.get("namespace") or c_cfg.get("default_namespace", "default")
                workload = target_cfg.get("workload", args.service)
                plan["k8s_current"] = k8s_deploy.inspect_workload(
                    c_cfg, ns, workload, kind=target_cfg.get("kind")
                )
            elif t_type == "ssh":
                s_cfg = get_ssh_server(cfg, target_cfg["server"])
                plan["ssh_mode"] = target_cfg.get("mode")
                plan["ssh_check"] = ssh_deploy.test_connection(s_cfg)

        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    summary: dict[str, Any] = {"service": args.service}
    if args.skip_build:
        image = args.image
        summary["build"] = {"skipped": True, "image": image}
    else:
        b_timeout = args.timeout or int(j_cfg.get("timeout_s", 900))
        poll_s = int(j_cfg.get("poll_interval_s", 5))
        b_res = jenkins_client.trigger_and_wait(
            session,
            base_url,
            job_name,
            merged_overrides,
            timeout_s=b_timeout,
            poll_interval_s=poll_s,
        )
        summary["build"] = b_res
        if b_res.get("result") != "SUCCESS" or not b_res.get("image"):
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 1
        image = b_res["image"]

    if args.only_build:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    assert target_cfg is not None
    t_type = target_cfg["type"]
    if t_type == "k8s":
        c_cfg = get_k8s_cluster(cfg, target_cfg["cluster"])
        ns = target_cfg.get("namespace") or c_cfg.get("default_namespace", "default")
        workload = target_cfg.get("workload", args.service)
        r_timeout = args.rollout_timeout or int(target_cfg.get("rollout_timeout_s", 300))
        d_res, d_code = k8s_deploy.deploy_workload(
            c_cfg,
            ns,
            workload,
            image,
            kind=target_cfg.get("kind"),
            container=target_cfg.get("container"),
            timeout=r_timeout,
            auto_rollback=args.auto_rollback,
        )
        summary["deploy"] = d_res
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return d_code

    if t_type == "ssh":
        s_cfg = get_ssh_server(cfg, target_cfg["server"])
        mode = target_cfg["mode"]
        client = ssh_deploy.open_ssh(s_cfg)
        try:
            if mode == "compose":
                d_res, d_code = ssh_deploy.deploy_compose(
                    client,
                    image,
                    target_cfg["workdir"],
                    service=target_cfg.get("compose_service"),
                    compose_file=target_cfg.get("compose_file"),
                    env_file=target_cfg.get("env_file"),
                    env_key=target_cfg.get("env_key"),
                )
            elif mode == "script":
                d_res, d_code = ssh_deploy.deploy_script(
                    client,
                    image,
                    target_cfg["script"],
                    target_cfg.get("args", ""),
                )
            elif mode == "docker-run":
                d_res, d_code = ssh_deploy.deploy_docker_run(
                    client,
                    image,
                    target_cfg["container"],
                    target_cfg["run_cmd"],
                    auto_rollback=args.auto_rollback,
                )
            elif mode == "remote-kubectl":
                d_res, d_code = ssh_deploy.deploy_remote_kubectl(
                    client,
                    image,
                    target_cfg["namespace"],
                    target_cfg.get("kind", "deployment"),
                    target_cfg["workload"],
                    target_cfg["container"],
                    kubeconfig=target_cfg.get("kubeconfig"),
                    timeout=args.rollout_timeout or int(target_cfg.get("rollout_timeout_s", 300)),
                )
            elif mode == "cmd":
                d_res, d_code = ssh_deploy.deploy_cmd(
                    client, image, target_cfg["cmd_template"]
                )
            else:
                raise ValueError(f"Unsupported SSH deploy mode: {mode}")
        finally:
            client.close()
        summary["deploy"] = d_res
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return d_code

    raise ValueError(f"Unsupported target type: {t_type}")


if __name__ == "__main__":
    sys.exit(main())
