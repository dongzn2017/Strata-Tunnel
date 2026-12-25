"""Config-driven dual-PC launcher & stopper for Project Maya (DeepSeek-V4.1-Flash over direct Ethernet).

Reads `.local/maya-dual.json` by default (copy from `examples/maya-dual.example.json`).
Supports presets:
  - --preset fast     (default): experts=5, disk_skip_w=0.25, reasoning_effort=15, thinking_budget=1024, think_loop_max=2
  - --preset balanced          : experts=5, disk_skip_w=0.20, reasoning_effort=25, thinking_budget=2048, think_loop_max=2
  - --preset full              : experts=6, disk_skip_w=0.0,  reasoning_effort=low, thinking_budget=4096, think_loop_max=0
"""
from __future__ import annotations

import argparse
import base64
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
from typing import Any

from maya_dual_config import LOCAL_DIR, PRESETS, ROOT, load_maya_config, peer_is_linux, peer_join, peer_path, ssh_base_cmd

SHIM_DIR = LOCAL_DIR / "maya-dual-shim"
PID_FILE = LOCAL_DIR / "maya-dual-pids.json"
PART_LOG = LOCAL_DIR / "maya-dual-part.log"
FRONT_LOG = LOCAL_DIR / "maya-dual-front.log"
SERVER_LOG = LOCAL_DIR / "maya-dual-server.log"
BRIDGE_LOG = LOCAL_DIR / "maya-dual-lan-bridge.log"
RUNTIME_CFG = LOCAL_DIR / "maya-dual.runtime.json"

REMOTE_AGENT_SOURCE = r'''import base64, json, os, subprocess, sys, threading

for s in (sys.stdin, sys.stdout, sys.stderr):
    try:
        s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

payload = json.loads(base64.b64decode(sys.argv[1]).decode("utf-8"))
env = dict(os.environ)
for k, v in (payload.get("env") or {}).items():
    env[str(k)] = str(v)

work_dir = payload.get("work_dir") or (r"D:\Maya-ds4" if os.name == "nt" else os.path.expanduser("~/maya-ds4"))
exe = payload.get("exe") or os.path.join(work_dir, "maya-ds4.exe" if os.name == "nt" else "maya-ds4")
if os.name != "nt" and os.path.isdir("/usr/local/cuda/lib64"):
    ld = env.get("LD_LIBRARY_PATH", "")
    if "/usr/local/cuda/lib64" not in ld.split(":"):
        env["LD_LIBRARY_PATH"] = "/usr/local/cuda/lib64" + (":" + ld if ld else "")
cmd = [exe] + [str(x) for x in payload.get("args", [])]
proc = subprocess.Popen(
    cmd,
    cwd=work_dir,
    env=env,
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    encoding="utf-8",
    errors="replace",
    bufsize=1,
)

def pump_out(src, dst):
    try:
        for line in src:
            dst.write(line)
            dst.flush()
    except Exception:
        pass

def pump_in():
    try:
        for line in sys.stdin:
            if proc.poll() is not None:
                break
            proc.stdin.write(line)
            proc.stdin.flush()
            if line.strip() == "QUIT":
                break
    except Exception:
        pass
    finally:
        if proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=4.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()

t1 = threading.Thread(target=pump_out, args=(proc.stdout, sys.stdout), daemon=True)
t2 = threading.Thread(target=pump_out, args=(proc.stderr, sys.stderr), daemon=True)
t3 = threading.Thread(target=pump_in, daemon=True)
t1.start(); t2.start(); t3.start()
try:
    rc = proc.wait()
finally:
    if proc.poll() is None:
        proc.kill()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
sys.exit(rc)
'''


def ssh_ps(cfg: dict[str, Any], ps_code: str, timeout: int = 30) -> str:
    full = "$ProgressPreference='SilentlyContinue'\n$ErrorActionPreference='SilentlyContinue'\n" + ps_code + "\nexit 0\n"
    b64 = base64.b64encode(full.encode("utf-16-le")).decode("ascii")
    return subprocess.check_output(
        ssh_base_cmd(cfg, connect_timeout=8) + [f"powershell -NoLogo -NoProfile -NonInteractive -EncodedCommand {b64}"],
        text=True, encoding="utf-8", errors="replace", timeout=timeout, stderr=subprocess.DEVNULL,
    )


def ssh_sh(cfg: dict[str, Any], sh_code: str, timeout: int = 15) -> str:
    return subprocess.check_output(
        ssh_base_cmd(cfg, connect_timeout=8) + [sh_code],
        stdin=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace", timeout=timeout, stderr=subprocess.DEVNULL,
    )


def local_ps(ps_code: str) -> str:
    full = "$ProgressPreference='SilentlyContinue'\n$ErrorActionPreference='SilentlyContinue'\n" + ps_code + "\nexit 0\n"
    b64 = base64.b64encode(full.encode("utf-16-le")).decode("ascii")
    return subprocess.check_output(
        ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", b64],
        text=True, encoding="utf-8", errors="replace", stderr=subprocess.DEVNULL,
    )


def cleanup_all(cfg: dict[str, Any], quiet: bool = False) -> None:
    host_name = cfg["host"].get("name", "host")
    peer_name = cfg["peer"].get("name", "peer")
    if not quiet:
        print(f"[Dual Stop] Cleaning up {host_name} and {peer_name} processes...", flush=True)

    if PID_FILE.exists():
        try:
            info = json.loads(PID_FILE.read_text(encoding="utf-8"))
            for key in ("bridge_pid", "server_pid", "part_pid"):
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

    subprocess.run(["taskkill", "/F", "/IM", "maya-ds4.exe"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    local_ps(
        "Get-CimInstance Win32_Process | Where-Object { "
        "  ($_.Name -eq 'python.exe' -and ($_.CommandLine -match 'maya-dual\\.runtime\\.json|maya_3060_front_shim\\.py|maya_lan_bridge\\.py')) "
        "  -or ($_.Name -eq 'ssh.exe' -and $_.CommandLine -match 'remote_front_agent\\.py') "
        "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )

    is_linux = peer_is_linux(cfg)
    try:
        if is_linux:
            ssh_sh(cfg, "pkill -9 -x maya-ds4 2>/dev/null || true; pkill -9 -f 'remote_front_agent\\.py' 2>/dev/null || true")
        else:
            ssh_ps(
                cfg,
                "taskkill /F /IM maya-ds4.exe 2>$null; "
                "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match 'remote_front_agent\\.py' } "
                "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
    except Exception as exc:
        if not quiet:
            print(f"[Dual Stop] Warning: SSH cleanup on {peer_name} returned {exc}", flush=True)

    r_host, r_peer = "?", "?"
    for _ in range(15):
        r_host = local_ps("@(Get-Process -Name maya-ds4 -ErrorAction SilentlyContinue).Count").strip()
        try:
            if is_linux:
                r_peer = ssh_sh(cfg, "pgrep -xc maya-ds4 2>/dev/null || echo 0").strip().splitlines()[-1]
            else:
                r_peer = ssh_ps(cfg, "@(Get-Process -Name maya-ds4 -ErrorAction SilentlyContinue).Count").strip()
        except Exception:
            r_peer = "?"
        if r_host == "0" and r_peer == "0":
            break
        time.sleep(1.0)

    if not quiet:
        print(f"[Dual Stop] Remaining maya-ds4 -> {host_name}: {r_host}, {peer_name}: {r_peer}", flush=True)


def install_shims_and_config(
    cfg: dict[str, Any],
    cfg_file: Path,
    eff: dict[str, Any],
) -> Path:
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    SHIM_DIR.mkdir(parents=True, exist_ok=True)

    host = cfg["host"]
    peer = cfg["peer"]
    is_linux = peer_is_linux(cfg)
    default_work = "/home/user/maya-ds4" if is_linux else r"D:\Maya-ds4"
    remote_work = peer_path(str(peer.get("work_dir", default_work)), is_linux)
    remote_py = peer_path(str(peer["python_exe"]), is_linux)
    remote_agent = peer_join(remote_work, "remote_front_agent.py", is_linux)

    shim_cmd = SHIM_DIR / "maya-ds4.cmd"
    shim_py = ROOT / "maya_3060_front_shim.py"
    shim_cmd.write_text(f'@echo off\r\n"{sys.executable}" -u "{shim_py}" %*\r\n', encoding="utf-8")

    if is_linux:
        upload_cmd = f'mkdir -p "{remote_work}" && cat > "{remote_agent}"'
    else:
        upload_cmd = f'"{remote_py}" -c "import os, sys; os.makedirs(r\'{remote_work}\', exist_ok=True); open(r\'{remote_agent}\', \'w\', encoding=\'utf-8\').write(sys.stdin.read())"'

    subprocess.run(
        ssh_base_cmd(cfg, connect_timeout=10) + [upload_cmd],
        input=REMOTE_AGENT_SOURCE,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )

    peer_pack = peer_path(str(peer.get("pack_dir") or host["pack_dir"]), is_linux)
    runtime = {
        "exe": str(shim_cmd),
        "args": [
            "--pack", peer_pack,
            "--remote-part", f"{host['link_ip']}:{eff['part_port']}",
            "--prefill-chunk", str(eff["prefill_chunk"]),
            "--max-context", str(eff["max_context"]),
            "--tp", "1",
            "--threads", "on",
            "--mmap-experts", "auto",
            "--vision", "off",
            "--reserve-mib", str(peer.get("reserve_mib", 800)),
            "--experts", str(eff["experts"]),
            "--ssd-cache", "auto",
            "--ssd-policy", "lfu",
            "--dspark", "on",
            "--cpu-threads", str(peer.get("cpu_threads", 10)),
        ],
        "cwd": str(host["upstream_dir"]),
        "tokenizer": str(host["tokenizer_dir"]).replace("/", "\\"),
        "model_name": cfg.get("model_name", "deepseek-v4.1-flash"),
        "gpu": [0],
        "sampling": eff["sampling"],
        "max_tokens": eff["max_tokens"],
        "fit_max_tokens": True,
        "reasoning_effort": eff["reasoning_effort"],
        "thinking_budget": eff["thinking_budget"],
        "host": eff["http_host"],
        "port": eff["http_port"],
        "web_ui": True,
        "env": {
            "MAYA_DUAL_CONFIG": str(cfg_file),
            "MAYA_DUAL_FRONT_LAYERS": str(eff["front_layers"]),
            "MAYA_PEER_STORE_ROOM_GB": str(peer.get("store_room_gb", 6)),
            "MAYA_MIXED_TRACE": "1",
        },
        "log": str(FRONT_LOG),
    }
    RUNTIME_CFG.write_text(json.dumps(runtime, indent=2), encoding="utf-8")
    return RUNTIME_CFG


def wait_http_ready(url: str, timeout_s: int, server_proc: subprocess.Popen, part_proc: subprocess.Popen) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if part_proc.poll() is not None:
            raise RuntimeError(f"Primary Part Server exited early (rc={part_proc.returncode}). See {PART_LOG}")
        if server_proc.poll() is not None:
            raise RuntimeError(f"serve.server exited early (rc={server_proc.returncode}). See {SERVER_LOG}")
        try:
            with urllib.request.urlopen(url, timeout=3.0) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        time.sleep(1.5)
    raise RuntimeError(f"Timed out waiting for {url} after {timeout_s}s. See {SERVER_LOG} and {FRONT_LOG}")


def _port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    s = socket.socket()
    s.settimeout(0.5)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def resolve_effective(cfg: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    host = cfg["host"]
    defaults = cfg.get("defaults", {})
    preset_name = args.preset or defaults.get("preset") or "fast"
    preset = PRESETS[preset_name]

    eff = {
        "preset": preset_name,
        "front_layers": args.front_layers if args.front_layers is not None else int(cfg.get("front_layers", 11)),
        "prefill_chunk": 8192 if args.long_ctx else int(defaults.get("prefill_chunk", 4096)),
        "max_context": args.max_context if args.max_context is not None else int(defaults.get("max_context", 131072)),
        "max_tokens": args.max_tokens if args.max_tokens is not None else int(defaults.get("max_tokens", 16384)),
        "experts": args.experts if args.experts is not None else int(preset["experts"]),
        "disk_skip_w": (
            args.disk_skip_w
            if args.disk_skip_w is not None
            else (float(preset["disk_skip_w"]) if args.preset else float(defaults.get("disk_skip_w", preset["disk_skip_w"])))
        ),
        "ram_skip_w": (
            args.ram_skip_w
            if args.ram_skip_w is not None
            else (0.0 if args.preset == "full" else float(defaults.get("ram_skip_w", 0.0)))
        ),
        "dspark_conf": args.dspark_conf if args.dspark_conf is not None else defaults.get("dspark_conf"),
        "reasoning_effort": args.reasoning_effort if args.reasoning_effort is not None else str(preset["reasoning_effort"]),
        "thinking_budget": args.thinking_budget if args.thinking_budget is not None else int(preset["thinking_budget"]),
        "think_loop_max": args.think_loop_max if args.think_loop_max is not None else int(preset["think_loop_max"]),
        "keep_thinking": False if args.no_keep_thinking else bool(defaults.get("keep_thinking", True)),
        "sampling": dict(defaults.get("sampling", {"temperature": 0.6, "top_p": 0.95, "min_p": 0.05, "presence_penalty": 0.4})),
        "http_host": args.host if args.host is not None else str(host.get("http_host", "0.0.0.0")),
        "http_port": args.port if args.port is not None else int(host.get("http_port", 8080)),
        "part_port": args.part_port if args.part_port is not None else int(host.get("part_port", 8092)),
        "lan_bridge_port": args.lan_bridge_port if args.lan_bridge_port is not None else int(host.get("lan_bridge_port", 8081)),
    }
    return eff


def start_cluster(cfg: dict[str, Any], cfg_file: Path, args: argparse.Namespace) -> int:
    host = cfg["host"]
    peer = cfg["peer"]
    eff = resolve_effective(cfg, args)
    front_layers = eff["front_layers"]
    lan_ip = str(host["lan_ip"])
    skip_str = f"{eff['disk_skip_w']:g}" if eff["disk_skip_w"] > 0 else "off"
    ram_skip_str = f"{eff['ram_skip_w']:g}" if eff["ram_skip_w"] > 0 else "off"

    cleanup_all(cfg, quiet=True)
    for lp in (PART_LOG, FRONT_LOG, SERVER_LOG, BRIDGE_LOG):
        try:
            if lp.exists():
                lp.unlink()
        except OSError:
            pass

    print("====================================================================", flush=True)
    print(f" Project Maya Dual-PC (Scheme A {front_layers}:{40 - front_layers}, {host['link_ip']} <-> {peer['link_ip']})", flush=True)
    print(f" Config     : {cfg_file} | preset={eff['preset']}", flush=True)
    mode_str = "LONG-CTX (8192)" if args.long_ctx else f"CHUNK {eff['prefill_chunk']}"
    print(f" Mode       : {mode_str}, experts={eff['experts']}/6, disk_skip_w={skip_str}, ram_skip_w={ram_skip_str}", flush=True)
    print(f" Defaults   : ctx={eff['max_context']}, out={eff['max_tokens']}, think={eff['thinking_budget']}/{eff['reasoning_effort']}, keep_thinking={'on' if eff['keep_thinking'] else 'off'}, loop_max={eff['think_loop_max']}", flush=True)
    print(f" Primary    : {host.get('name', 'host')} layers {front_layers}..39 + Head + DSpark (port {eff['part_port']})", flush=True)
    print(f" Peer       : {peer.get('name', 'peer')} layers 0..{front_layers - 1} -> {host['link_ip']}:{eff['part_port']}", flush=True)
    print(f" Listen     : http://{eff['http_host']}:{eff['http_port']}/  (Local: 127.0.0.1:{eff['http_port']}, LAN: {lan_ip}:{eff['http_port']})", flush=True)
    print("====================================================================", flush=True)

    runtime_cfg_path = install_shims_and_config(cfg, cfg_file, eff)

    env_part = dict(os.environ)
    cuda_path = str(host["cuda_path"]).replace("/", "\\")
    env_part["CUDA_PATH"] = cuda_path
    env_part["PATH"] = rf"{cuda_path}\bin;{cuda_path}\bin\x64;" + env_part.get("PATH", "")
    env_part["DS4_STORE_ROOM_GB"] = str(host.get("store_room_gb", 4))
    env_part["MAYA_DS4_DENSE_REQ"] = str(host.get("dense_req", "q5_k"))
    env_part["DS4_BORROW"] = "0"
    env_part["MAYA_MIXED_TRACE"] = "1"
    if eff["disk_skip_w"] > 0:
        env_part["MAYA_DS4_DISK_SKIP_W"] = f"{eff['disk_skip_w']:g}"
    else:
        env_part.pop("MAYA_DS4_DISK_SKIP_W", None)
    if eff["ram_skip_w"] > 0:
        env_part["MAYA_DS4_RAM_SKIP_W"] = f"{eff['ram_skip_w']:g}"
    else:
        env_part.pop("MAYA_DS4_RAM_SKIP_W", None)
    if eff.get("dspark_conf") is not None:
        env_part["DS4_DSPARK_CONF"] = f"{float(eff['dspark_conf']):g}"

    part_cmd = [
        str(host["exe"]),
        "--pack", str(host["pack_dir"]).replace("/", "\\"),
        "--part-from", str(front_layers),
        "--part-serve", str(eff["part_port"]),
        "--prefill-chunk", str(eff["prefill_chunk"]),
        "--max-context", str(eff["max_context"]),
        "--tp", "1",
        "--threads", "on",
        "--mmap-experts", "auto",
        "--vision", "off",
        "--reserve-mib", str(host.get("reserve_mib", 600)),
        "--experts", str(eff["experts"]),
        "--ssd-cache", "auto",
        "--ssd-policy", "lfu",
        "--dspark", "on",
        "--cpu-threads", str(host.get("cpu_threads", 10)),
    ]

    print(f"[1/3] Starting Primary Part Server (log: {PART_LOG})...", flush=True)
    part_f = open(PART_LOG, "w", encoding="utf-8", errors="replace")
    detach_flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    part_flags = detach_flags if args.detach else 0
    part_proc = subprocess.Popen(
        part_cmd, cwd=str(host["upstream_dir"]), env=env_part,
        stdin=subprocess.DEVNULL if args.detach else None,
        stdout=part_f, stderr=subprocess.STDOUT,
        creationflags=part_flags,
    )

    t0 = time.time()
    needle = f"ds4 pool: part server on port {eff['part_port']}"
    part_ready = False
    while time.time() - t0 < 180:
        if part_proc.poll() is not None:
            part_f.close()
            cleanup_all(cfg, quiet=True)
            raise RuntimeError(f"Primary Part Server exited (rc={part_proc.returncode}). Log: {PART_LOG}")
        if PART_LOG.exists() and needle in PART_LOG.read_text(encoding="utf-8", errors="replace"):
            part_ready = True
            break
        time.sleep(1.0)
    if not part_ready:
        part_f.close()
        cleanup_all(cfg, quiet=True)
        raise RuntimeError(f"Primary Part Server ready timeout. Log: {PART_LOG}")
    print(f"[1/3] Primary Part Server ready ({time.time() - t0:.1f}s).", flush=True)

    env_srv = dict(os.environ)
    env_srv["PYTHONIOENCODING"] = "utf-8"
    if eff["keep_thinking"]:
        env_srv["MAYA_DS4_KEEP_THINKING"] = "1"
    else:
        env_srv.pop("MAYA_DS4_KEEP_THINKING", None)
    if eff["think_loop_max"] > 0:
        env_srv["MAYA_DS4_THINK_LOOP_MAX"] = str(eff["think_loop_max"])
    else:
        env_srv.pop("MAYA_DS4_THINK_LOOP_MAX", None)

    srv_cmd = [
        sys.executable, "-u", "-m", "serve.server",
        "--engine", "maya",
        "--config", str(runtime_cfg_path),
        "--host", eff["http_host"],
        "--port", str(eff["http_port"]),
    ]
    print(f"[2/3] Starting WebUI/API ({eff['http_host']}:{eff['http_port']}) + Peer Front (log: {SERVER_LOG})...", flush=True)
    srv_f = open(SERVER_LOG, "w", encoding="utf-8", errors="replace")
    srv_flags = detach_flags if args.detach else 0
    srv_proc = subprocess.Popen(
        srv_cmd, cwd=str(host["upstream_dir"]), env=env_srv,
        stdin=subprocess.DEVNULL if args.detach else None,
        stdout=srv_f, stderr=subprocess.STDOUT,
        creationflags=srv_flags,
    )

    bridge_proc = None
    bridge_f = None
    if not args.no_lan_bridge and eff["lan_bridge_port"] != eff["http_port"]:
        if _port_in_use(eff["lan_bridge_port"], "127.0.0.1") or _port_in_use(eff["lan_bridge_port"], lan_ip):
            print(f"[3/3] Port {eff['lan_bridge_port']} already in use (keeping existing LAN bridge).", flush=True)
        else:
            bridge_f = open(BRIDGE_LOG, "w", encoding="utf-8", errors="replace")
            bridge_cmd = [
                sys.executable, "-u", str(ROOT / "maya_lan_bridge.py"),
                "--port", str(eff["lan_bridge_port"]),
                "--upstream-port", str(eff["http_port"]),
                "--lan-ip", lan_ip,
                "--thinking-budget", str(eff["thinking_budget"]),
                "--reasoning-effort", str(eff["reasoning_effort"]),
                "--front-layers", str(front_layers),
            ]
            bridge_proc = subprocess.Popen(
                bridge_cmd, cwd=str(ROOT), env=env_srv,
                stdin=subprocess.DEVNULL if args.detach else None,
                stdout=bridge_f, stderr=subprocess.STDOUT,
                creationflags=srv_flags,
            )
            print(f"[3/3] Started LAN {eff['lan_bridge_port']} compatibility bridge -> 127.0.0.1:{eff['http_port']}", flush=True)

    PID_FILE.write_text(json.dumps({
        "part_pid": part_proc.pid,
        "server_pid": srv_proc.pid,
        "bridge_pid": bridge_proc.pid if bridge_proc else None,
        "config": str(cfg_file),
        **eff,
    }, indent=2), encoding="utf-8")

    try:
        wait_http_ready(f"http://127.0.0.1:{eff['http_port']}/v1/models", 240, srv_proc, part_proc)
    except Exception:
        part_f.close()
        srv_f.close()
        if bridge_f:
            bridge_f.close()
        cleanup_all(cfg, quiet=False)
        raise

    print(f"[READY] WebUI   : http://127.0.0.1:{eff['http_port']}/  |  http://{lan_ip}:{eff['http_port']}/", flush=True)
    print(f"[READY] Monitor : http://127.0.0.1:{eff['http_port']}/#monitor  |  http://{lan_ip}:{eff['http_port']}/#monitor", flush=True)
    print(f"[READY] API     : http://{lan_ip}:{eff['http_port']}/v1  (OpenAI /v1/chat/completions, Anthropic /v1/messages)", flush=True)
    if bridge_proc is not None:
        print(f"[READY] LAN {eff['lan_bridge_port']}: http://{lan_ip}:{eff['lan_bridge_port']}/metrics  |  http://{lan_ip}:{eff['lan_bridge_port']}/v1", flush=True)

    if args.detach:
        print("[DETACHED] Running in background. Run Stop-Maya-Dual.cmd (or --stop) to shut down both PCs.", flush=True)
        part_f.close()
        srv_f.close()
        if bridge_f:
            bridge_f.close()
        return 0

    print("[RUNNING] Press Ctrl+C to cleanly stop both PCs.", flush=True)
    def _on_sig(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _on_sig)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _on_sig)

    try:
        while True:
            if part_proc.poll() is not None:
                print(f"[EXIT] Primary Part Server exited (rc={part_proc.returncode}). Stopping cluster...", flush=True)
                break
            if srv_proc.poll() is not None:
                print(f"[EXIT] serve.server exited (rc={srv_proc.returncode}). Stopping cluster...", flush=True)
                break
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\n[SIGINT] Shutting down dual-PC cluster...", flush=True)
    finally:
        part_f.close()
        srv_f.close()
        if bridge_f:
            bridge_f.close()
        cleanup_all(cfg, quiet=False)
    return 0


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Project Maya Dual-PC config-driven launcher and stopper")
    ap.add_argument("--config", help="Path to maya-dual.json (default: .local/maya-dual.json)")
    ap.add_argument("--preset", choices=list(PRESETS.keys()), help="Speed/quality preset: fast, balanced, full")
    ap.add_argument("--long-ctx", action="store_true", help="Switch --prefill-chunk from 4096 to 8192")
    ap.add_argument("--front-layers", type=int, help="Number of front layers on peer (e.g., 11 -> 11:29 split)")
    ap.add_argument("--experts", type=int, choices=[4, 5, 6], help="Active experts per token")
    ap.add_argument("--disk-skip-w", type=float, help="MAYA_DS4_DISK_SKIP_W on primary Part (0 disables)")
    ap.add_argument("--ram-skip-w", type=float, help="MAYA_DS4_RAM_SKIP_W on primary Part (0 disables)")
    ap.add_argument("--dspark-conf", type=float, help="DS4_DSPARK_CONF speculative draft confidence threshold (default engine 0.50; 0.25 recommended)")
    ap.add_argument("--host", help="HTTP bind address for WebUI/API")
    ap.add_argument("--port", type=int, help="WebUI/API port")
    ap.add_argument("--max-context", type=int, help="Context window tokens")
    ap.add_argument("--max-tokens", type=int, help="Default max output tokens")
    ap.add_argument("--thinking-budget", type=int, help="Default thinking budget tokens")
    ap.add_argument("--reasoning-effort", help="DeepSeek reasoning effort: 1..100 or low/high/max")
    ap.add_argument("--think-loop-max", type=int, help="Close thinking after N backtrack hits (0=off)")
    ap.add_argument("--no-keep-thinking", action="store_true", help="Disable MAYA_DS4_KEEP_THINKING=1")
    ap.add_argument("--lan-bridge-port", type=int, help="LAN compatibility bridge port")
    ap.add_argument("--no-lan-bridge", action="store_true", help="Disable built-in LAN compatibility bridge")
    ap.add_argument("--part-port", type=int, help="Primary Part Server TCP port")
    ap.add_argument("--detach", action="store_true", help="Start in background and exit after HTTP ready")
    ap.add_argument("--stop", action="store_true", help="Stop dual-PC processes on both PCs")
    return ap.parse_args()


if __name__ == "__main__":
    a = parse_args()
    config, cfg_path = load_maya_config(a.config)
    if a.stop:
        cleanup_all(config, quiet=False)
        raise SystemExit(0)
    raise SystemExit(start_cluster(config, cfg_path, a))
