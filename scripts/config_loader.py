"""Configuration loader for auto-deploy skill."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


DEFAULT_CONFIG_PATH = Path.home() / ".config" / "auto-deploy" / "config.json"


def get_config_path(config_path: str | None = None) -> Path:
    """Resolve configuration file path from argument, env var, or default."""
    if config_path:
        return Path(config_path).expanduser()
    env_path = os.environ.get("AUTO_DEPLOY_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_CONFIG_PATH


def load_config(config_path: str | None = None) -> dict[str, Any]:
    """Load and parse config.json as UTF-8."""
    path = get_config_path(config_path)
    if not path.exists():
        raise FileNotFoundError(
            f"Config file not found: {path}. Create it or set AUTO_DEPLOY_CONFIG."
        )
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def get_jenkins_config(cfg: dict[str, Any], name: str = "default") -> dict[str, Any]:
    """Get Jenkins instance config with optional environment variable overrides."""
    jenkins_map = cfg.get("jenkins", {})
    if name not in jenkins_map:
        available = ", ".join(jenkins_map.keys()) or "(none)"
        raise KeyError(f"Jenkins instance '{name}' not found. Available: {available}")
    entry = dict(jenkins_map[name])
    if os.environ.get("AUTO_DEPLOY_JENKINS_URL"):
        entry["url"] = os.environ["AUTO_DEPLOY_JENKINS_URL"]
    if os.environ.get("AUTO_DEPLOY_JENKINS_USER"):
        entry["username"] = os.environ["AUTO_DEPLOY_JENKINS_USER"]
    if os.environ.get("AUTO_DEPLOY_JENKINS_TOKEN"):
        entry["password"] = os.environ["AUTO_DEPLOY_JENKINS_TOKEN"]
    entry["url"] = str(entry["url"]).rstrip("/")
    return entry


def get_k8s_cluster(cfg: dict[str, Any], alias: str) -> dict[str, Any]:
    """Get Kubernetes cluster config by alias."""
    clusters = cfg.get("k8s_clusters", {})
    if alias not in clusters:
        available = ", ".join(clusters.keys()) or "(none)"
        raise KeyError(f"K8s cluster '{alias}' not found. Available: {available}")
    entry = dict(clusters[alias])
    if "kubeconfig" in entry and entry["kubeconfig"]:
        entry["kubeconfig"] = str(Path(entry["kubeconfig"]).expanduser())
    return entry


def get_ssh_server(cfg: dict[str, Any], alias: str) -> dict[str, Any]:
    """Get SSH server config by alias."""
    servers = cfg.get("ssh_servers", {})
    if alias not in servers:
        available = ", ".join(servers.keys()) or "(none)"
        raise KeyError(f"SSH server '{alias}' not found. Available: {available}")
    entry = dict(servers[alias])
    if entry.get("key_path"):
        entry["key_path"] = str(Path(entry["key_path"]).expanduser())
    return entry


def get_service_config(cfg: dict[str, Any], service_name: str) -> dict[str, Any] | None:
    """Get service mapping config, or None if not registered."""
    return cfg.get("services", {}).get(service_name)
