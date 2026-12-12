"""Shared configuration loader and presets for Strata-Tunnel Project Maya dual-PC scripts."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
LOCAL_DIR = ROOT / ".local"
DEFAULT_CONFIG_PATH = LOCAL_DIR / "maya-dual.json"
EXAMPLE_CONFIG_PATH = ROOT / "examples" / "maya-dual.example.json"

PRESETS: dict[str, dict[str, Any]] = {
    "full": {
        "experts": 6,
        "disk_skip_w": 0.0,
        "reasoning_effort": "low",
        "thinking_budget": 4096,
        "think_loop_max": 0,
    },
    "balanced": {
        "experts": 5,
        "disk_skip_w": 0.20,
        "reasoning_effort": "25",
        "thinking_budget": 2048,
        "think_loop_max": 2,
    },
    "fast": {
        "experts": 5,
        "disk_skip_w": 0.25,
        "reasoning_effort": "15",
        "thinking_budget": 1024,
        "think_loop_max": 2,
    },
}


def resolve_path(raw: str, base_dir: Path = ROOT) -> Path:
    p = Path(raw)
    if p.is_absolute():
        return p
    return (base_dir / p).resolve()


def load_maya_config(config_path: str | Path | None = None) -> tuple[dict[str, Any], Path]:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if not path.is_file():
        if config_path:
            raise FileNotFoundError(f"Maya dual config not found: {path}")
        if EXAMPLE_CONFIG_PATH.is_file():
            path = EXAMPLE_CONFIG_PATH
        else:
            raise FileNotFoundError(f"Missing both {DEFAULT_CONFIG_PATH} and {EXAMPLE_CONFIG_PATH}")
    data = json.loads(path.read_text(encoding="utf-8"))
    cfg = copy.deepcopy(data)

    host = cfg.setdefault("host", {})
    peer = cfg.setdefault("peer", {})
    defaults = cfg.setdefault("defaults", {})

    # Normalize local paths on primary host relative to repo root
    for key in ("upstream_dir", "exe"):
        if host.get(key):
            host[key] = str(resolve_path(host[key], ROOT))
    defaults.setdefault("sampling", {
        "temperature": 0.6,
        "top_p": 0.95,
        "min_p": 0.05,
        "presence_penalty": 0.4,
    })
    peer.setdefault("work_dir", "D:/Maya-ds4")
    peer.setdefault("sync_port", 55009)
    return cfg, path


def peer_is_linux(cfg: dict[str, Any]) -> bool:
    return str(cfg.get("peer", {}).get("platform", "windows")).strip().lower() == "linux"


def peer_path(raw: str, is_linux: bool) -> str:
    return raw.replace("\\", "/") if is_linux else raw.replace("/", "\\")


def peer_join(base: str, name: str, is_linux: bool) -> str:
    if is_linux:
        return base.replace("\\", "/").rstrip("/") + "/" + name.lstrip("/")
    return base.replace("/", "\\").rstrip("\\") + "\\" + name.lstrip("\\")


def ssh_target(cfg: dict[str, Any]) -> str:
    peer = cfg["peer"]
    return f"{peer['ssh_user']}@{peer['link_ip']}"


def ssh_base_cmd(cfg: dict[str, Any], connect_timeout: int = 8) -> list[str]:
    peer = cfg["peer"]
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}"]
    if peer.get("ssh_key"):
        cmd.extend(["-i", str(peer["ssh_key"])])
    cmd.append(ssh_target(cfg))
    return cmd
