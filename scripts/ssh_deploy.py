"""Linux server SSH deployment helper supporting compose, script, docker-run, remote-kubectl, and cmd."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
import time
from typing import Any

import paramiko

from config_loader import get_ssh_server, load_config

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


def open_ssh(server_cfg: dict[str, Any]) -> paramiko.SSHClient:
    """Connect to a remote Linux host via Paramiko using key_path or password."""
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    connect_kwargs: dict[str, Any] = {
        "hostname": server_cfg["host"],
        "port": int(server_cfg.get("port", 22)),
        "username": server_cfg["username"],
        "timeout": 15,
    }
    if server_cfg.get("key_path"):
        connect_kwargs["key_filename"] = server_cfg["key_path"]
    elif server_cfg.get("password"):
        connect_kwargs["password"] = server_cfg["password"]
    client.connect(**connect_kwargs)
    return client


def run_remote(
    client: paramiko.SSHClient, cmd: str, timeout: int = 300
) -> tuple[int, str, str]:
    """Execute a shell command on the remote host and return (exit_code, stdout, stderr)."""
    _, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    exit_code = stdout.channel.recv_exit_status()
    out_str = stdout.read().decode("utf-8", errors="replace").strip()
    err_str = stderr.read().decode("utf-8", errors="replace").strip()
    return exit_code, out_str, err_str


def test_connection(server_cfg: dict[str, Any]) -> dict[str, Any]:
    """Verify SSH connectivity and return remote host identity."""
    client = open_ssh(server_cfg)
    try:
        code, out, err = run_remote(client, "hostname && whoami && uname -srm", timeout=15)
        lines = out.splitlines()
        return {
            "ok": code == 0,
            "host": server_cfg["host"],
            "hostname": lines[0] if len(lines) > 0 else "",
            "user": lines[1] if len(lines) > 1 else server_cfg["username"],
            "uname": lines[2] if len(lines) > 2 else "",
            "stderr": err,
        }
    finally:
        client.close()


def deploy_compose(
    client: paramiko.SSHClient,
    image: str,
    workdir: str,
    service: str | None = None,
    compose_file: str | None = None,
    env_file: str | None = None,
    env_key: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Deploy via docker compose / docker-compose."""
    _, compose_bin, _ = run_remote(
        client,
        "if docker compose version >/dev/null 2>&1; then echo 'docker compose'; else echo 'docker-compose'; fi",
        timeout=15,
    )
    compose_bin = compose_bin or "docker compose"
    file_flag = f"-f {shlex.quote(compose_file)}" if compose_file else ""
    svc_arg = shlex.quote(service) if service else ""

    steps_log: list[str] = []
    if env_file and env_key:
        update_py = (
            f"python3 -c \"from pathlib import Path; p=Path({env_file!r}); "
            f"lines=p.read_text(encoding='utf-8').splitlines() if p.exists() else []; "
            f"k={env_key!r}; found=False; out=[]; "
            f"[out.append(f'{{k}}={image}') or (found:=True) if l.startswith(k+'=') else out.append(l) for l in lines]; "
            f"out.append(f'{{k}}={image}') if not found else None; "
            f"p.write_text('\\n'.join(out)+'\\n', encoding='utf-8')\""
        )
        # Use POSIX awk/sed fallback if python3 is unavailable
        update_cmd = (
            f"cd {shlex.quote(workdir)} && "
            f"if grep -q '^{env_key}=' {shlex.quote(env_file)} 2>/dev/null; then "
            f"sed -i 's|^{env_key}=.*|{env_key}={image}|' {shlex.quote(env_file)}; "
            f"else echo '{env_key}={image}' >> {shlex.quote(env_file)}; fi"
        )
        code, out, err = run_remote(client, update_cmd, timeout=30)
        steps_log.append(f"update_env({code}): {out or err}")
        if code != 0:
            return {"status": "FAILED", "mode": "compose", "steps": steps_log}, 1

    pull_cmd = f"cd {shlex.quote(workdir)} && {compose_bin} {file_flag} pull {svc_arg}"
    code, out, err = run_remote(client, pull_cmd, timeout=300)
    steps_log.append(f"pull({code}): {(out or err)[-400:]}")
    if code != 0:
        return {"status": "FAILED", "mode": "compose", "steps": steps_log}, 1

    up_cmd = f"cd {shlex.quote(workdir)} && {compose_bin} {file_flag} up -d {svc_arg}"
    code, out, err = run_remote(client, up_cmd, timeout=120)
    steps_log.append(f"up({code}): {(out or err)[-400:]}")

    ps_cmd = f"cd {shlex.quote(workdir)} && {compose_bin} {file_flag} ps {svc_arg}"
    _, ps_out, _ = run_remote(client, ps_cmd, timeout=30)
    return {
        "status": "SUCCESS" if code == 0 else "FAILED",
        "mode": "compose",
        "image": image,
        "ps": ps_out,
        "steps": steps_log,
    }, (0 if code == 0 else 1)


def deploy_docker_run(
    client: paramiko.SSHClient,
    image: str,
    container: str,
    run_cmd_template: str,
    auto_rollback: bool = False,
) -> tuple[dict[str, Any], int]:
    """Deploy a bare container via docker pull + rename old to <name>-prev + docker run."""
    c_q = shlex.quote(container)
    prev_q = shlex.quote(f"{container}-prev")
    img_q = shlex.quote(image)

    code, out, err = run_remote(client, f"docker pull {img_q}", timeout=300)
    if code != 0:
        return {
            "status": "FAILED",
            "mode": "docker-run",
            "stage": "pull",
            "error": err or out,
        }, 1

    prep_cmd = (
        f"if docker ps -a --format '{{{{.Names}}}}' | grep -qx {c_q}; then "
        f"docker rm -f {prev_q} >/dev/null 2>&1 || true; "
        f"docker stop {c_q} >/dev/null 2>&1 || true; "
        f"docker rename {c_q} {prev_q}; "
        f"fi"
    )
    code, out, err = run_remote(client, prep_cmd, timeout=60)
    if code != 0:
        return {
            "status": "FAILED",
            "mode": "docker-run",
            "stage": "backup_old",
            "error": err or out,
        }, 1

    formatted_run = run_cmd_template.format(image=image, name=container)
    code, out, err = run_remote(client, formatted_run, timeout=120)
    if code != 0:
        result: dict[str, Any] = {
            "status": "FAILED",
            "mode": "docker-run",
            "stage": "docker_run",
            "error": err or out,
        }
        if auto_rollback:
            rb_res, _ = rollback_docker_run(client, container)
            result["auto_rollback"] = rb_res
        return result, 1

    time.sleep(3)
    chk_code, chk_out, _ = run_remote(
        client, f"docker inspect -f '{{{{.State.Running}}}}' {c_q}", timeout=15
    )
    running = chk_code == 0 and chk_out.strip().lower() == "true"
    if not running:
        _, logs_out, logs_err = run_remote(
            client, f"docker logs --tail 50 {c_q}", timeout=20
        )
        result = {
            "status": "FAILED",
            "mode": "docker-run",
            "stage": "health_check",
            "container": container,
            "image": image,
            "logs_tail": (logs_out or logs_err),
        }
        if auto_rollback:
            rb_res, _ = rollback_docker_run(client, container)
            result["auto_rollback"] = rb_res
        return result, 1

    return {
        "status": "SUCCESS",
        "mode": "docker-run",
        "container": container,
        "image": image,
        "container_id": out,
        "backup_container": f"{container}-prev",
    }, 0


def rollback_docker_run(
    client: paramiko.SSHClient, container: str
) -> tuple[dict[str, Any], int]:
    """Restore <container>-prev back to <container> and start it."""
    c_q = shlex.quote(container)
    prev_q = shlex.quote(f"{container}-prev")
    cmd = (
        f"docker rm -f {c_q} >/dev/null 2>&1 || true; "
        f"docker rename {prev_q} {c_q} && docker start {c_q}"
    )
    code, out, err = run_remote(client, cmd, timeout=60)
    return {
        "status": "ROLLED_BACK" if code == 0 else "ROLLBACK_FAILED",
        "mode": "docker-run",
        "container": container,
        "output": out or err,
    }, (0 if code == 0 else 1)


def deploy_script(
    client: paramiko.SSHClient, image: str, script_path: str, extra_args: str = ""
) -> tuple[dict[str, Any], int]:
    """Run a custom deployment script on the remote server."""
    if extra_args and "{image}" in extra_args:
        formatted_args = extra_args.format(image=shlex.quote(image))
        cmd = f"bash {shlex.quote(script_path)} {formatted_args}"
    elif extra_args:
        cmd = f"bash {shlex.quote(script_path)} {extra_args} {shlex.quote(image)}"
    else:
        cmd = f"bash {shlex.quote(script_path)} {shlex.quote(image)}"

    code, out, err = run_remote(client, cmd, timeout=300)
    return {
        "status": "SUCCESS" if code == 0 else "FAILED",
        "mode": "script",
        "script": script_path,
        "image": image,
        "exit_code": code,
        "stdout_tail": "\n".join(out.splitlines()[-30:]),
        "stderr_tail": "\n".join(err.splitlines()[-20:]),
    }, (0 if code == 0 else 1)


def deploy_remote_kubectl(
    client: paramiko.SSHClient,
    image: str,
    namespace: str,
    kind: str,
    workload: str,
    container: str,
    kubeconfig: str | None = None,
    timeout: int = 300,
) -> tuple[dict[str, Any], int]:
    """Run kubectl set image + rollout status on a remote host over SSH."""
    kc_flag = f"--kubeconfig {shlex.quote(kubeconfig)} " if kubeconfig else ""
    base = f"kubectl {kc_flag}-n {shlex.quote(namespace)}"
    cmd = (
        f"{base} set image {shlex.quote(kind)}/{shlex.quote(workload)} "
        f"{shlex.quote(container)}={shlex.quote(image)} && "
        f"{base} rollout status {shlex.quote(kind)}/{shlex.quote(workload)} --timeout={timeout}s"
    )
    code, out, err = run_remote(client, cmd, timeout=timeout + 30)
    return {
        "status": "SUCCESS" if code == 0 else "FAILED",
        "mode": "remote-kubectl",
        "namespace": namespace,
        "kind": kind,
        "workload": workload,
        "container": container,
        "image": image,
        "output": out or err,
    }, (0 if code == 0 else 1)


def deploy_cmd(
    client: paramiko.SSHClient, image: str, cmd_template: str
) -> tuple[dict[str, Any], int]:
    """Execute an arbitrary shell command template containing {image}."""
    cmd = cmd_template.format(image=image)
    code, out, err = run_remote(client, cmd, timeout=300)
    return {
        "status": "SUCCESS" if code == 0 else "FAILED",
        "mode": "cmd",
        "image": image,
        "exit_code": code,
        "stdout_tail": "\n".join(out.splitlines()[-30:]),
        "stderr_tail": "\n".join(err.splitlines()[-20:]),
    }, (0 if code == 0 else 1)


def main() -> int:
    parser = argparse.ArgumentParser(description="Linux SSH deployment helper")
    parser.add_argument("--config", help="Path to config.json")
    sub = parser.add_subparsers(dest="command", required=True)

    p_test = sub.add_parser("test", help="Test SSH connectivity")
    p_test.add_argument("--server", required=True, help="SSH server alias in config.json")

    p_dep = sub.add_parser("deploy", help="Deploy image to Linux server via SSH")
    p_dep.add_argument("--server", required=True)
    p_dep.add_argument(
        "--mode",
        required=True,
        choices=["compose", "script", "docker-run", "remote-kubectl", "cmd"],
    )
    p_dep.add_argument("--image", required=True)
    p_dep.add_argument("--workdir")
    p_dep.add_argument("--service")
    p_dep.add_argument("--compose-file")
    p_dep.add_argument("--env-file")
    p_dep.add_argument("--env-key")
    p_dep.add_argument("--script")
    p_dep.add_argument("--args", default="")
    p_dep.add_argument("--container")
    p_dep.add_argument("--run-cmd")
    p_dep.add_argument("--namespace", "-n")
    p_dep.add_argument("--kind", default="deployment")
    p_dep.add_argument("--workload")
    p_dep.add_argument("--kubeconfig")
    p_dep.add_argument("--timeout", type=int, default=300)
    p_dep.add_argument("--cmd-template")
    p_dep.add_argument("--auto-rollback", action="store_true")

    p_rb = sub.add_parser("rollback", help="Rollback SSH deployment")
    p_rb.add_argument("--server", required=True)
    p_rb.add_argument(
        "--mode",
        required=True,
        choices=["docker-run", "remote-kubectl", "script", "cmd"],
    )
    p_rb.add_argument("--container")
    p_rb.add_argument("--namespace", "-n")
    p_rb.add_argument("--kind", default="deployment")
    p_rb.add_argument("--workload")
    p_rb.add_argument("--kubeconfig")
    p_rb.add_argument("--timeout", type=int, default=300)
    p_rb.add_argument("--script")
    p_rb.add_argument("--cmd-template")

    args = parser.parse_args()
    cfg = load_config(args.config)
    srv = get_ssh_server(cfg, args.server)

    if args.command == "test":
        print(json.dumps(test_connection(srv), ensure_ascii=False, indent=2))
        return 0

    client = open_ssh(srv)
    try:
        if args.command == "deploy":
            if args.mode == "compose":
                if not args.workdir:
                    raise ValueError("--workdir is required for compose mode")
                data, code = deploy_compose(
                    client,
                    args.image,
                    args.workdir,
                    service=args.service,
                    compose_file=args.compose_file,
                    env_file=args.env_file,
                    env_key=args.env_key,
                )
            elif args.mode == "script":
                if not args.script:
                    raise ValueError("--script is required for script mode")
                data, code = deploy_script(client, args.image, args.script, args.args)
            elif args.mode == "docker-run":
                if not args.container or not args.run_cmd:
                    raise ValueError("--container and --run-cmd are required for docker-run mode")
                data, code = deploy_docker_run(
                    client,
                    args.image,
                    args.container,
                    args.run_cmd,
                    auto_rollback=args.auto_rollback,
                )
            elif args.mode == "remote-kubectl":
                if not args.namespace or not args.workload or not args.container:
                    raise ValueError(
                        "--namespace, --workload, and --container are required for remote-kubectl mode"
                    )
                data, code = deploy_remote_kubectl(
                    client,
                    args.image,
                    args.namespace,
                    args.kind,
                    args.workload,
                    args.container,
                    kubeconfig=args.kubeconfig,
                    timeout=args.timeout,
                )
            elif args.mode == "cmd":
                if not args.cmd_template:
                    raise ValueError("--cmd-template is required for cmd mode")
                data, code = deploy_cmd(client, args.image, args.cmd_template)
            else:
                raise ValueError(f"Unsupported mode: {args.mode}")
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return code

        if args.command == "rollback":
            if args.mode == "docker-run":
                if not args.container:
                    raise ValueError("--container is required for docker-run rollback")
                data, code = rollback_docker_run(client, args.container)
            elif args.mode == "remote-kubectl":
                if not args.namespace or not args.workload:
                    raise ValueError("--namespace and --workload are required for remote-kubectl rollback")
                kc_flag = f"--kubeconfig {shlex.quote(args.kubeconfig)} " if args.kubeconfig else ""
                base = f"kubectl {kc_flag}-n {shlex.quote(args.namespace)}"
                cmd = (
                    f"{base} rollout undo {shlex.quote(args.kind)}/{shlex.quote(args.workload)} && "
                    f"{base} rollout status {shlex.quote(args.kind)}/{shlex.quote(args.workload)} --timeout={args.timeout}s"
                )
                rc, out, err = run_remote(client, cmd, timeout=args.timeout + 30)
                data = {
                    "status": "ROLLED_BACK" if rc == 0 else "ROLLBACK_FAILED",
                    "mode": "remote-kubectl",
                    "output": out or err,
                }
                code = 0 if rc == 0 else 1
            elif args.mode == "script":
                if not args.script:
                    raise ValueError("--script is required for script rollback")
                rc, out, err = run_remote(client, f"bash {shlex.quote(args.script)}", timeout=300)
                data = {"status": "ROLLED_BACK" if rc == 0 else "ROLLBACK_FAILED", "output": out or err}
                code = 0 if rc == 0 else 1
            elif args.mode == "cmd":
                if not args.cmd_template:
                    raise ValueError("--cmd-template is required for cmd rollback")
                rc, out, err = run_remote(client, args.cmd_template, timeout=300)
                data = {"status": "ROLLED_BACK" if rc == 0 else "ROLLBACK_FAILED", "output": out or err}
                code = 0 if rc == 0 else 1
            else:
                raise ValueError(f"Unsupported rollback mode: {args.mode}")
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return code
    finally:
        client.close()

    return 1


if __name__ == "__main__":
    sys.exit(main())
