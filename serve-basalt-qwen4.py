"""Standalone launcher & stopper for Basalt v0.7.3 + Qwen4-35B-A3B-NVFP4.basalt on RTX 5070.

Defaults:
  - Model        : D:/Models/Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt
  - Context      : 524288 (512K)
  - KV Cache     : k8v4 (configurable via --kv k8v4|nvfp4|int8|fp16)
  - VRAM Reserve : 356 MiB (configurable via --vram-reserve-mib N)
  - Max Output   : 32768 (32K, exposed to clients & bridge; fit_max_tokens=true)
  - Thinking     : reasoning_budget_tokens=16384 (16K), reasoning_effort=high, thinking_loop_tokens=0 (unlimited)
  - Endpoints    : http://0.0.0.0:8080/v1 (OpenAI/Anthropic + WebUI/Monitor) + optional :8081 LAN bridge
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCAL_DIR = ROOT / ".local"
BASALT_ROOT = LOCAL_DIR / "basalt-v0.7.3" / "basalt-v0.7.3-windows-x64"
BASALT_EXE = BASALT_ROOT / "bin" / "basalt.exe"
DEFAULT_MODEL = Path(r"D:\Models\Qwen4-35B-A3B-Basalt\Qwen4-35B-A3B-NVFP4.basalt")
CUDA_PATH = os.environ.get("CUDA_PATH", "")

PID_FILE = LOCAL_DIR / "basalt-qwen4-pids.json"
RUNTIME_CFG = LOCAL_DIR / "basalt-qwen4.runtime.json"
SERVER_LOG = LOCAL_DIR / "basalt-qwen4-server.log"
BRIDGE_LOG = LOCAL_DIR / "basalt-qwen4-lan-bridge.log"


def _port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    s = socket.socket()
    s.settimeout(0.5)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def cleanup_all(quiet: bool = False) -> None:
    if not quiet:
        print("[Basalt Stop] Stopping Basalt Qwen4-35B-A3B processes...", flush=True)
    if PID_FILE.exists():
        try:
            info = json.loads(PID_FILE.read_text(encoding="utf-8"))
            for key in ("bridge_pid", "server_pid"):
                pid = info.get(key)
                if pid:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        try:
            PID_FILE.unlink()
        except OSError:
            pass

    subprocess.run(["taskkill", "/F", "/IM", "basalt.exe"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["taskkill", "/F", "/IM", "basalt-vision.exe"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not quiet:
        print("[Basalt Stop] Done.", flush=True)


def write_runtime_config(args: argparse.Namespace) -> Path:
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    model_entry: dict = {
        "model": str(Path(args.model).resolve()).replace("\\", "/"),
        "alias": args.alias,
        "gpu": str(args.gpu),
        "max-context": args.max_context,
        "kv": args.kv,
        "ple-io": args.ple_io,
    }
    if args.vision != "off":
        model_entry["vision"] = args.vision

    cfg = {
        "version": 2,
        "models": [model_entry],
        "engine": {
            "resident-experts": True,
            "vram-reserve-mib": args.vram_reserve_mib,
            "fit-max-tokens": True,
            "reasoning-effort": args.reasoning_effort,
            "reasoning-budget-tokens": args.thinking_budget,
            "thinking-loop-tokens": args.thinking_loop_tokens,
        },
        "server": {
            "host": args.host,
            "port": args.port,
        },
    }
    RUNTIME_CFG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return RUNTIME_CFG


def wait_http_ready(url: str, timeout_s: int, proc: subprocess.Popen) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if proc.poll() is not None:
            raise RuntimeError(f"Basalt server exited early (rc={proc.returncode}). See {SERVER_LOG}")
        try:
            with urllib.request.urlopen(url, timeout=3.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("data"):
                        return
        except Exception:
            pass
        time.sleep(1.5)
    raise RuntimeError(f"Timed out waiting for {url} after {timeout_s}s. See {SERVER_LOG}")


def start_server(args: argparse.Namespace) -> int:
    model_path = Path(args.model)
    if not BASALT_EXE.is_file():
        raise FileNotFoundError(f"Missing Basalt binary: {BASALT_EXE}")
    if not model_path.is_file():
        raise FileNotFoundError(f"Missing .basalt model file: {model_path}")

    lan_ip = os.environ.get("STRATA_LAN_IP", "127.0.0.1")
    cleanup_all(quiet=True)
    for lp in (SERVER_LOG, BRIDGE_LOG):
        try:
            if lp.exists():
                lp.unlink()
        except OSError:
            pass

    cfg_path = write_runtime_config(args)

    print("====================================================================", flush=True)
    print(f" Basalt v0.7.3 Standalone — {args.alias} (RTX 5070)", flush=True)
    print(f" Model        : {model_path}", flush=True)
    print(f" Context / KV : {args.max_context} ({args.max_context // 1024}K) | KV={args.kv} | PLE={args.ple_io} | Vision={args.vision}", flush=True)
    print(f" VRAM Reserve : {args.vram_reserve_mib} MiB (--vram-reserve-mib)", flush=True)
    print(f" Gen Defaults : max_tokens={args.max_tokens} | thinking_budget={args.thinking_budget} | effort={args.reasoning_effort} | loop_tokens={args.thinking_loop_tokens}", flush=True)
    print(f" Listen       : http://{args.host}:{args.port}/ (Local: 127.0.0.1:{args.port}, LAN: {lan_ip}:{args.port})", flush=True)
    print("====================================================================", flush=True)

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["CUDA_PATH"] = CUDA_PATH
    env["PATH"] = rf"{CUDA_PATH}\bin;{CUDA_PATH}\bin\x64;" + env.get("PATH", "")

    cmd = [
        str(BASALT_EXE), "serve",
        "--config", str(cfg_path),
        "--python", sys.executable,
    ]
    detach_flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    flags = detach_flags if args.detach else 0

    print(f"[1/2] Starting Basalt server (log: {SERVER_LOG})...", flush=True)
    srv_f = open(SERVER_LOG, "w", encoding="utf-8", errors="replace")
    srv_proc = subprocess.Popen(
        cmd, cwd=str(BASALT_ROOT), env=env,
        stdin=subprocess.DEVNULL if args.detach else None,
        stdout=srv_f, stderr=subprocess.STDOUT,
        creationflags=flags,
    )

    bridge_proc = None
    bridge_f = None
    if not args.no_lan_bridge and args.lan_bridge_port != args.port:
        if _port_in_use(args.lan_bridge_port, "127.0.0.1") or _port_in_use(args.lan_bridge_port, lan_ip):
            print(f"[2/2] Port {args.lan_bridge_port} already in use (keeping existing LAN bridge).", flush=True)
        else:
            bridge_f = open(BRIDGE_LOG, "w", encoding="utf-8", errors="replace")
            bridge_cmd = [
                sys.executable, "-u", str(ROOT / "maya_lan_bridge.py"),
                "--port", str(args.lan_bridge_port),
                "--upstream-port", str(args.port),
                "--lan-ip", lan_ip,
                "--thinking-budget", str(args.thinking_budget),
                "--reasoning-effort", str(args.reasoning_effort),
                "--front-layers", "0",
                "--max-tokens", str(args.max_tokens),
                "--engine-name", "basalt-qwen4",
                "--topology", f"5070[single-gpu,kv={args.kv},ple={args.ple_io}]",
            ]
            bridge_proc = subprocess.Popen(
                bridge_cmd, cwd=str(ROOT), env=env,
                stdin=subprocess.DEVNULL if args.detach else None,
                stdout=bridge_f, stderr=subprocess.STDOUT,
                creationflags=flags,
            )
            print(f"[2/2] Started LAN {args.lan_bridge_port} compatibility bridge -> 127.0.0.1:{args.port}", flush=True)

    PID_FILE.write_text(json.dumps({
        "server_pid": srv_proc.pid,
        "bridge_pid": bridge_proc.pid if bridge_proc else None,
        "model": str(model_path),
        "alias": args.alias,
        "host": args.host,
        "port": args.port,
        "max_context": args.max_context,
        "max_tokens": args.max_tokens,
        "thinking_budget": args.thinking_budget,
        "kv": args.kv,
        "vram_reserve_mib": args.vram_reserve_mib,
    }, indent=2), encoding="utf-8")

    try:
        wait_http_ready(f"http://127.0.0.1:{args.port}/v1/models", 240, srv_proc)
    except Exception:
        srv_f.close()
        if bridge_f:
            bridge_f.close()
        cleanup_all(quiet=False)
        raise

    print(f"[READY] WebUI   : http://127.0.0.1:{args.port}/  |  http://{lan_ip}:{args.port}/", flush=True)
    print(f"[READY] API     : http://{lan_ip}:{args.port}/v1  (OpenAI /v1/chat/completions, Anthropic /v1/messages)", flush=True)
    if bridge_proc is not None:
        print(f"[READY] LAN 8081: http://{lan_ip}:{args.lan_bridge_port}/metrics  |  http://{lan_ip}:{args.lan_bridge_port}/v1", flush=True)

    if args.detach:
        print("[DETACHED] Running in background. Run Stop-Basalt-Qwen4.cmd (or --stop) to shut down.", flush=True)
        srv_f.close()
        if bridge_f:
            bridge_f.close()
        return 0

    print("[RUNNING] Press Ctrl+C to cleanly stop Basalt.", flush=True)
    def _on_sig(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _on_sig)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _on_sig)

    try:
        while srv_proc.poll() is None:
            time.sleep(1.0)
        print(f"[EXIT] Basalt server exited (rc={srv_proc.returncode}).", flush=True)
    except KeyboardInterrupt:
        print("\n[SIGINT] Shutting down Basalt...", flush=True)
    finally:
        srv_f.close()
        if bridge_f:
            bridge_f.close()
        cleanup_all(quiet=False)
    return 0


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Standalone Basalt v0.7.3 launcher for Qwen4-35B-A3B")
    ap.add_argument("--model", default=str(DEFAULT_MODEL), help="Path to .basalt model file")
    ap.add_argument("--alias", default="qwen4-35b-a3b", help="Model alias exposed on /v1/models")
    ap.add_argument("--gpu", default="0", help="GPU index (default: 0)")
    ap.add_argument("--max-context", type=int, default=524288, help="Context length (default: 524288 / 512K)")
    ap.add_argument("--max-tokens", type=int, default=32768, help="Target max output tokens (default: 32768 / 32K)")
    ap.add_argument("--thinking-budget", type=int, default=16384, help="Thinking budget tokens (default: 16384 / 16K)")
    ap.add_argument("--thinking-loop-tokens", type=int, default=0, help="Stop thinking if one token repeats N times in a row (0 = off/unlimited, default: 0)")
    ap.add_argument("--reasoning-effort", default="high", choices=["none", "low", "medium", "high", "xhigh", "max"], help="Default reasoning effort (default: high)")
    ap.add_argument("--kv", default="k8v4", choices=["k8v4", "nvfp4", "int8", "q4_0", "k8v5", "fp16"], help="KV cache format (default: k8v4)")
    ap.add_argument("--vram-reserve-mib", type=int, default=356, help="VRAM left free on GPU in MiB (default: 356, adjustable)")
    ap.add_argument("--ple-io", default="ram", choices=["ram", "direct"], help="PLE n-gram table mode: ram (fast, ~10.7 GiB RAM) or direct (NVMe)")
    ap.add_argument("--vision", default="off", help="Vision mode: off (default) or dynamic")
    ap.add_argument("--host", default="0.0.0.0", help="HTTP bind address (default: 0.0.0.0)")
    ap.add_argument("--port", type=int, default=8080, help="HTTP port (default: 8080)")
    ap.add_argument("--lan-bridge-port", type=int, default=8081, help="8081 compatibility bridge port (default: 8081)")
    ap.add_argument("--no-lan-bridge", action="store_true", help="Disable 8081 compatibility bridge")
    ap.add_argument("--detach", action="store_true", help="Start in background and exit after HTTP ready")
    ap.add_argument("--stop", action="store_true", help="Stop running Basalt processes")
    return ap.parse_args()


if __name__ == "__main__":
    a = parse_args()
    if a.stop:
        cleanup_all(quiet=False)
        raise SystemExit(0)
    raise SystemExit(start_server(a))
