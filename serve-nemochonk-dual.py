"""Decoupled Dual-PC Orchestrator for Mistral 5 Nano (NemoChonk-Nano-95B) on llama.cpp:
Primary GPU runs the 95B UD-Q4_K_XL main model with --moe-cache-mib + -lm dio (0 RPC sync on text),
while Linux Peer GPU exclusively hosts the 3.14 GB BF16 vision projector (mmproj) via RPC0.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / ".local" / "nemochonk-dual.json"
EXAMPLE_CONFIG = ROOT / "examples" / "nemochonk-dual.example.json"


def load_config(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"Config not found: {path}\nCopy {EXAMPLE_CONFIG} to {DEFAULT_CONFIG} and fill in your paths.")
    return json.loads(path.read_text(encoding="utf-8"))


def ssh_cmd(peer: dict, remote: str, timeout: int = 10) -> list[str]:
    cmd = ["ssh", "-o", "BatchMode=yes", f"-o", f"ConnectTimeout={timeout}"]
    if peer.get("ssh_key"):
        cmd.extend(["-i", str(peer["ssh_key"])])
    cmd.append(f"{peer['ssh_user']}@{peer['link_ip']}")
    cmd.append(remote)
    return cmd


def port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def stop_cluster(cfg: dict) -> int:
    peer = cfg.get("peer") or {}
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/IM", "llama-server.exe"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.run(["pkill", "-x", "llama-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    if peer.get("link_ip"):
        subprocess.run(
            ssh_cmd(peer, "pkill -x ggml-rpc-server 2>/dev/null || true"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
        )
    print("Stopped primary llama-server and peer ggml-rpc-server.")
    for label, cmd in [
        ("Primary GPU", ["nvidia-smi", "--query-gpu=name,memory.used,memory.free", "--format=csv,noheader"]),
        ("Peer GPU   ", ssh_cmd(peer, "nvidia-smi --query-gpu=name,memory.used,memory.free --format=csv,noheader")) if peer.get("link_ip") else (None, None),
    ]:
        if not cmd:
            continue
        try:
            out = subprocess.check_output(cmd, text=True, timeout=8).strip()
            print(f"  {label}: {out}")
        except Exception as e:
            print(f"  {label}: (unavailable: {e})")
    return 0


def ensure_peer_rpc(peer: dict) -> None:
    link_ip = peer["link_ip"]
    rpc_port = int(peer.get("rpc_port", 50052))
    exe = peer["rpc_server_exe"]
    lib_dir = peer.get("rpc_lib_dir") or str(Path(exe).parent).replace("\\", "/")
    dev = peer.get("device", "CUDA0")
    cache_flag = "-c" if peer.get("enable_cache", True) else ""
    remote = (
        f"pgrep -x ggml-rpc-server >/dev/null || "
        f"(nohup setsid env LD_LIBRARY_PATH='{lib_dir}' '{exe}' -H {link_ip} -p {rpc_port} -d {dev} {cache_flag} "
        f"</dev/null >/tmp/llama-rpc.log 2>&1 & sleep 2; pgrep -x ggml-rpc-server >/dev/null)"
    )
    print(f"[1/3] Ensuring peer ggml-rpc-server on {link_ip}:{rpc_port} ({dev})...", flush=True)
    subprocess.run(ssh_cmd(peer, remote, timeout=10), check=True, timeout=25)


def ensure_monitor(cfg: dict) -> None:
    host = cfg["host"]
    peer = cfg.get("peer") or {}
    mport = int(host.get("monitor_port", 8765))
    if port_open("127.0.0.1", mport):
        print(f"[2/3] Dual-PC monitor already listening on :{mport}", flush=True)
        return
    mon_script = ROOT / "llamacpp_dual_monitor.py"
    cmd = [
        sys.executable, "-X", "utf8", "-u", str(mon_script),
        "--bind", "0.0.0.0",
        "--port", str(mport),
        "--upstream", f"http://127.0.0.1:{int(host.get('port', 8080))}",
        "--host-name", str(host.get("name", "primary")),
        "--peer-name", str(peer.get("name", "peer")),
    ]
    if peer.get("link_ip"):
        cmd.extend(["--peer-ip", str(peer["link_ip"]), "--peer-user", str(peer.get("ssh_user", "vic"))])
        if peer.get("ssh_key"):
            cmd.extend(["--ssh-key", str(peer["ssh_key"])])
    for cidr in host.get("allowed_lan_cidrs") or []:
        cmd.extend(["--allow-cidr", str(cidr)])
    print(f"[2/3] Launching Dual-PC live monitor on :{mport}...", flush=True)
    kwargs = {"cwd": str(ROOT)}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
    subprocess.Popen(cmd, **kwargs)


def start_cluster(cfg: dict, no_vision: bool, no_monitor: bool) -> int:
    host = cfg["host"]
    peer = cfg.get("peer") or {}
    use_peer_vision = (not no_vision) and bool(host.get("mmproj_path")) and bool(peer.get("link_ip"))

    if use_peer_vision:
        ensure_peer_rpc(peer)
    if not no_monitor:
        ensure_monitor(cfg)

    exe = Path(host["llama_server_exe"])
    if not exe.exists():
        raise FileNotFoundError(f"llama-server binary not found: {exe}")

    env = dict(os.environ)
    extra_paths = [str(exe.parent)]
    if host.get("cuda_dll_dir"):
        extra_paths.insert(0, str(host["cuda_dll_dir"]))
    env["PATH"] = os.pathsep.join(extra_paths + [env.get("PATH", "")])

    cmd = [
        str(exe),
        "-m", str(host["model_path"]),
        "--host", str(host.get("host_bind", "0.0.0.0")),
        "--port", str(int(host.get("port", 8080))),
        "-fit", "off",
        "-ngl", "99",
        "-cmoe",
        "--moe-cache-mib", str(int(host.get("moe_cache_mib", 3264))),
        "--moe-cache-cpu-share", str(host.get("moe_cache_cpu_share", 0.9)),
        "-lm", str(host.get("load_mode", "dio")),
        "-t", str(int(host.get("threads", 6))),
        "-tb", str(int(host.get("threads_batch", 6))),
        "-fa", "on",
        "-c", str(int(host.get("context", 131072))),
        "-n", str(int(host.get("max_output", 16384))),
        "--reasoning-budget", str(int(host.get("reasoning_budget", 4096))),
        "-ub", str(int(host.get("ubatch", 2048))),
        "-b", str(int(host.get("batch", 2048))),
        "--parallel", str(int(host.get("parallel", 1))),
        "-ctk", str(host.get("kv_k", "f8_e4m3")),
        "-ctv", str(host.get("kv_v", "f8_e4m3")),
        "--metrics",
        "--jinja",
        "--alias", str(host.get("alias", "NemoChonk-Nano-95B-A7B-UD-Q4_K_XL")),
    ]

    if use_peer_vision:
        cmd.extend([
            "--rpc", f"{peer['link_ip']}:{int(peer.get('rpc_port', 50052))}",
            "--device", str(host.get("device", "CUDA0")),
            "--mmproj", str(host["mmproj_path"]),
            "--mmproj-device", "RPC0",
        ])
        if host.get("image_max_tokens"):
            cmd.extend(["--image-max-tokens", str(int(host["image_max_tokens"]))])
    elif (not no_vision) and host.get("mmproj_path"):
        cmd.extend(["--mmproj", str(host["mmproj_path"]), "--no-mmproj-offload"])
        if host.get("image_max_tokens"):
            cmd.extend(["--image-max-tokens", str(int(host["image_max_tokens"]))])

    if host.get("chat_template_file"):
        cmd.extend(["--chat-template-file", str(host["chat_template_file"])])

    print("=" * 72)
    print(f" Strata-Tunnel v0.7.5 | Decoupled Dual-PC llama.cpp ({host.get('alias')})")
    print(f" Primary : {host.get('name')} ({host.get('device', 'CUDA0')}) | MoE Cache {host.get('moe_cache_mib')} MiB (share {host.get('moe_cache_cpu_share')}, -lm {host.get('load_mode', 'dio')})")
    print(f" Vision  : {'Peer RPC0 ' + peer['link_ip'] + ':' + str(peer.get('rpc_port', 50052)) if use_peer_vision else ('CPU --no-mmproj-offload' if (not no_vision and host.get('mmproj_path')) else 'OFF')}")
    print(f" Context : {host.get('context')} | KV {host.get('kv_k')}/{host.get('kv_v')} | Out {host.get('max_output')} | Think {host.get('reasoning_budget')}")
    print(f" API/UI  : http://127.0.0.1:{host.get('port', 8080)}/  (Monitor :{host.get('monitor_port', 8765)})")
    print("=" * 72, flush=True)

    return subprocess.call(cmd, env=env)


def main() -> int:
    ap = argparse.ArgumentParser(description="Strata-Tunnel v0.7.5 Decoupled Dual-PC NemoChonk Launcher")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--stop", action="store_true", help="Stop primary llama-server and peer ggml-rpc-server")
    ap.add_argument("--no-vision", action="store_true", help="Run text-only on primary GPU without peer RPC")
    ap.add_argument("--no-monitor", action="store_true", help="Do not launch the :8765 dual-PC monitor")
    args = ap.parse_args()

    cfg = load_config(args.config)
    if args.stop:
        return stop_cluster(cfg)
    return start_cluster(cfg, no_vision=args.no_vision, no_monitor=args.no_monitor)


if __name__ == "__main__":
    raise SystemExit(main())
