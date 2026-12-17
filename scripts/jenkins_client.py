"""Jenkins API client for job discovery, parameter inspection, triggering builds, and image extraction."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from typing import Any
from urllib.parse import quote

import requests

from config_loader import get_jenkins_config, load_config

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


IMAGE_PATTERNS = [
    re.compile(
        r"([a-zA-Z0-9._-]+(?::\d+)?/[a-zA-Z0-9._/-]+:[a-zA-Z0-9._-]+)\s*\|\|\s*push\s*成功"
    ),
    re.compile(
        r"(?:docker\s+push|Successfully\s+tagged|Pushed\s+image)\s+([a-zA-Z0-9._-]+(?::\d+)?/[a-zA-Z0-9._/-]+:[a-zA-Z0-9._-]+)"
    ),
]
REPO_LINE_RE = re.compile(r"The push refers to repository \[([^\]]+)\]")
DIGEST_LINE_RE = re.compile(r"^([a-zA-Z0-9._-]+):\s+digest:\s+sha256:[0-9a-f]+", re.MULTILINE)


def job_to_api_path(job_name: str) -> str:
    """Convert flat or folder-separated job name into Jenkins /job/... path."""
    parts = [p for p in job_name.strip("/").split("/") if p]
    return "".join(f"/job/{quote(part, safe='')}" for part in parts)


def extract_image_from_console(console_text: str) -> str | None:
    """Extract the final pushed Docker image reference from Jenkins console output."""
    for pattern in IMAGE_PATTERNS:
        matches = pattern.findall(console_text)
        if matches:
            return matches[-1].strip()

    repos = REPO_LINE_RE.findall(console_text)
    digests = DIGEST_LINE_RE.findall(console_text)
    if repos and digests:
        return f"{repos[-1].strip()}:{digests[-1].strip()}"
    return None


def make_session(jenkins_cfg: dict[str, Any]) -> tuple[requests.Session, str]:
    """Create an authenticated requests.Session and return (session, base_url)."""
    session = requests.Session()
    session.trust_env = bool(jenkins_cfg.get("use_proxy", False))
    session.auth = (jenkins_cfg["username"], str(jenkins_cfg["password"]))
    return session, jenkins_cfg["url"].rstrip("/")


def get_crumb(session: requests.Session, base_url: str) -> dict[str, str]:
    """Fetch CSRF crumb header if Jenkins crumbIssuer is enabled."""
    resp = session.get(f"{base_url}/crumbIssuer/api/json", timeout=15)
    if resp.status_code == 200:
        data = resp.json()
        field = data.get("crumbRequestField")
        crumb = data.get("crumb")
        if field and crumb:
            return {field: crumb}
    return {}


def list_jobs(
    session: requests.Session,
    base_url: str,
    query: str = "",
    max_depth: int = 2,
    prefix: str = "",
    api_prefix: str = "",
    depth: int = 0,
) -> list[dict[str, str]]:
    """Recursively list Jenkins jobs (including Folder contents up to max_depth)."""
    url = f"{base_url}{api_prefix}/api/json?tree=jobs[name,_class,url]"
    resp = session.get(url, timeout=15)
    resp.raise_for_status()
    items = resp.json().get("jobs", [])
    results: list[dict[str, str]] = []
    q = query.lower().strip()

    for item in items:
        name = item.get("name", "")
        cls = item.get("_class", "")
        full_name = f"{prefix}/{name}" if prefix else name
        short_cls = cls.split(".")[-1] if cls else ""
        if "Folder" in cls and depth < max_depth:
            results.extend(
                list_jobs(
                    session,
                    base_url,
                    query=query,
                    max_depth=max_depth,
                    prefix=full_name,
                    api_prefix=f"{api_prefix}/job/{quote(name, safe='')}",
                    depth=depth + 1,
                )
            )
        else:
            if not q or q in full_name.lower():
                results.append(
                    {
                        "name": full_name,
                        "type": short_cls,
                        "url": item.get("url", ""),
                    }
                )
    return results


def parse_job_parameters(job_json: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract parameter definitions from Jenkins job API JSON."""
    params: list[dict[str, Any]] = []
    for prop in job_json.get("property", []):
        for p in prop.get("parameterDefinitions", []):
            default_obj = p.get("defaultParameterValue") or {}
            params.append(
                {
                    "name": p.get("name"),
                    "type": p.get("type"),
                    "description": p.get("description", ""),
                    "default": default_obj.get("value"),
                    "choices": p.get("choices"),
                }
            )
    return params


def inspect_job(
    session: requests.Session, base_url: str, job_name: str
) -> dict[str, Any]:
    """Inspect a Jenkins job's parameters and last successful build image."""
    job_path = job_to_api_path(job_name)
    resp = session.get(f"{base_url}{job_path}/api/json", timeout=15)
    resp.raise_for_status()
    job_json = resp.json()

    params = parse_job_parameters(job_json)
    last_success = job_json.get("lastSuccessfulBuild") or {}
    last_info: dict[str, Any] | None = None

    if last_success.get("number"):
        num = last_success["number"]
        b_resp = session.get(f"{base_url}{job_path}/{num}/api/json", timeout=15)
        b_resp.raise_for_status()
        b_json = b_resp.json()
        used_params: dict[str, Any] = {}
        for act in b_json.get("actions", []):
            if "parameters" in act:
                for p in act["parameters"]:
                    used_params[p.get("name")] = p.get("value")

        c_resp = session.get(f"{base_url}{job_path}/{num}/consoleText", timeout=20)
        image = extract_image_from_console(c_resp.text) if c_resp.status_code == 200 else None
        last_info = {
            "number": num,
            "result": b_json.get("result"),
            "duration_s": round(b_json.get("duration", 0) / 1000.0, 1),
            "parameters": used_params,
            "image": image,
            "console_url": f"{base_url}{job_path}/{num}/console",
        }

    return {
        "job": job_name,
        "buildable": job_json.get("buildable", False),
        "parameters": params,
        "last_successful_build": last_info,
    }


def trigger_and_wait(
    session: requests.Session,
    base_url: str,
    job_name: str,
    param_overrides: dict[str, str],
    timeout_s: int = 900,
    poll_interval_s: int = 5,
) -> dict[str, Any]:
    """Trigger a Jenkins build with merged defaults, wait for completion, and extract image."""
    job_path = job_to_api_path(job_name)
    job_resp = session.get(f"{base_url}{job_path}/api/json", timeout=15)
    job_resp.raise_for_status()
    job_json = job_resp.json()

    param_defs = parse_job_parameters(job_json)
    merged_params: dict[str, str] = {}
    for p in param_defs:
        name = p.get("name")
        if not name:
            continue
        default_val = p.get("default")
        merged_params[name] = "" if default_val is None else str(default_val)

    for k, v in param_overrides.items():
        merged_params[k] = v

    headers = get_crumb(session, base_url)
    if param_defs:
        trigger_url = f"{base_url}{job_path}/buildWithParameters"
        resp = session.post(trigger_url, data=merged_params, headers=headers, timeout=20)
    else:
        trigger_url = f"{base_url}{job_path}/build"
        resp = session.post(trigger_url, headers=headers, timeout=20)

    if resp.status_code not in (200, 201, 202):
        raise RuntimeError(
            f"Failed to trigger build ({resp.status_code}): {resp.text[:400]}"
        )

    queue_url = resp.headers.get("Location")
    if not queue_url:
        raise RuntimeError("Jenkins did not return a Queue Location header.")
    queue_api = f"{queue_url.rstrip('/')}/api/json"

    deadline = time.time() + timeout_s
    build_number: int | None = None
    print(f"[jenkins] Queued {job_name}, waiting for build number...", file=sys.stderr)

    while time.time() < deadline:
        q_resp = session.get(queue_api, timeout=15)
        if q_resp.status_code == 200:
            q_json = q_resp.json()
            if q_json.get("cancelled"):
                raise RuntimeError("Jenkins queued build was cancelled.")
            executable = q_json.get("executable") or {}
            if executable.get("number"):
                build_number = int(executable["number"])
                break
        time.sleep(min(poll_interval_s, 3))

    if build_number is None:
        raise TimeoutError(f"Timed out waiting for Jenkins queue item: {queue_url}")

    build_api = f"{base_url}{job_path}/{build_number}/api/json"
    console_url = f"{base_url}{job_path}/{build_number}/console"
    print(f"[jenkins] Build #{build_number} started: {console_url}", file=sys.stderr)

    b_json: dict[str, Any] = {}
    while time.time() < deadline:
        b_resp = session.get(build_api, timeout=15)
        b_resp.raise_for_status()
        b_json = b_resp.json()
        if not b_json.get("building", False):
            break
        print(f"[jenkins] Build #{build_number} still running...", file=sys.stderr)
        time.sleep(poll_interval_s)
    else:
        raise TimeoutError(f"Build #{build_number} timed out after {timeout_s}s: {console_url}")

    c_resp = session.get(f"{base_url}{job_path}/{build_number}/consoleText", timeout=30)
    console_text = c_resp.text if c_resp.status_code == 200 else ""
    image = extract_image_from_console(console_text)
    result = b_json.get("result")

    output: dict[str, Any] = {
        "job": job_name,
        "build_number": build_number,
        "result": result,
        "duration_s": round(b_json.get("duration", 0) / 1000.0, 1),
        "image": image,
        "console_url": console_url,
        "params_used": merged_params,
    }
    if result != "SUCCESS":
        output["console_tail"] = "\n".join(console_text.splitlines()[-40:])
    return output


def parse_kv_params(items: list[str] | None) -> dict[str, str]:
    """Parse KEY=VAL CLI arguments into a dictionary."""
    result: dict[str, str] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"Invalid --param '{item}', expected KEY=VAL")
        k, v = item.split("=", 1)
        result[k.strip()] = v
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Jenkins API client for auto-deploy")
    parser.add_argument("--config", help="Path to config.json")
    parser.add_argument("--jenkins", default="default", help="Jenkins alias in config.json")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list-jobs", help="Search Jenkins jobs")
    p_list.add_argument("--query", default="", help="Case-insensitive filter")
    p_list.add_argument("--max-depth", type=int, default=2)

    p_insp = sub.add_parser("inspect-job", help="Inspect job parameters and last image")
    p_insp.add_argument("--job", required=True, help="Jenkins job name or folder/job")

    p_build = sub.add_parser("build", help="Trigger build and wait for image")
    p_build.add_argument("--job", required=True, help="Jenkins job name or folder/job")
    p_build.add_argument("--param", action="append", help="Override parameter KEY=VAL")
    p_build.add_argument("--timeout", type=int, default=None, help="Build timeout seconds")
    p_build.add_argument("--poll", type=int, default=None, help="Poll interval seconds")

    args = parser.parse_args()
    cfg = load_config(args.config)
    j_cfg = get_jenkins_config(cfg, args.jenkins)
    session, base_url = make_session(j_cfg)

    if args.command == "list-jobs":
        data = list_jobs(session, base_url, query=args.query, max_depth=args.max_depth)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.command == "inspect-job":
        data = inspect_job(session, base_url, args.job)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.command == "build":
        overrides = parse_kv_params(args.param)
        timeout_s = args.timeout or int(j_cfg.get("timeout_s", 900))
        poll_s = args.poll or int(j_cfg.get("poll_interval_s", 5))
        data = trigger_and_wait(
            session,
            base_url,
            args.job,
            overrides,
            timeout_s=timeout_s,
            poll_interval_s=poll_s,
        )
        print(json.dumps(data, ensure_ascii=False, indent=2))
        if data.get("result") != "SUCCESS" or not data.get("image"):
            return 1
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
