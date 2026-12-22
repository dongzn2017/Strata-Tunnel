#!/usr/bin/env python3
"""255 Cockpit profile launcher: tmux cleanup, 3060 gpu-guard, VRAM guard, ordered launch, SSH tunnels."""
from __future__ import annotations

import argparse
import os
import pathlib
import shlex
import signal
import subprocess
import sys
import time
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent
PROFILES_PATH = ROOT / "profiles.toml"
TUNNEL_PID_DIR = ROOT / ".run"


def run_ssh(host: str, script: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, "tr -d '\\r' | bash"]
    return subprocess.run(
        cmd,
        input=script,
        text=True,
        check=check,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def stop_local_tunnels() -> None:
    if not TUNNEL_PID_DIR.exists():
        return
    for pid_file in TUNNEL_PID_DIR.glob("tunnel-*.pid"):
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
        pid_file.unlink(missing_ok=True)


def kill_remote_sessions(host: str, sessions: list[str]) -> None:
    if not sessions:
        return
    quoted = " ".join(shlex.quote(s) for s in sessions)
    script = f"""
if command -v tmux >/dev/null 2>&1; then
  for s in {quoted}; do
    if tmux has-session -t "$s" 2>/dev/null; then
      echo "[{host}] stopping tmux session: $s"
      tmux send-keys -t "$s" C-c || true
      sleep 1
      tmux kill-session -t "$s" || true
    fi
  done
fi
"""
    run_ssh(host, script, check=False)


def run_gpu_guard_3060(action: str, force: bool) -> int:
    flag = " --force" if force else ""
    print(f"[3060] gpu-guard.py {action}{flag}")
    res = run_ssh("3060", f"python3 ~/gpu-guard.py {shlex.quote(action)}{flag}", check=False)
    return res.returncode


def wait_vram_clear(host: str, max_mib: int, timeout_s: int) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        res = run_ssh(
            host,
            "nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits | head -n1",
            check=False,
            capture=True,
        )
        raw = (res.stdout or "").strip()
        if res.returncode == 0 and raw.isdigit():
            used = int(raw)
            print(f"[{host}] VRAM used: {used} MiB (target <= {max_mib} MiB)")
            if used <= max_mib:
                return True
        time.sleep(1.0)
    return False


def start_remote_step(host: str, session: str, cmd: str, wait_port: int | None, timeout_s: int) -> None:
    q_sess = shlex.quote(session)
    q_cmd = shlex.quote(cmd)
    print(f"[{host}] starting tmux session '{session}'")
    run_ssh(
        host,
        f"tmux has-session -t {q_sess} 2>/dev/null && tmux kill-session -t {q_sess} || true\n"
        f"tmux new-session -d -s {q_sess} bash -lc {q_cmd}\n",
        check=True,
    )
    if wait_port:
        print(f"[{host}] waiting for TCP port {wait_port} (timeout {timeout_s}s)...")
        wait_script = f"""
end=$(( $(date +%s) + {int(timeout_s)} ))
while [ "$(date +%s)" -lt "$end" ]; do
  if ss -tlnH | awk '{{print $4}}' | grep -qE '(:|\\.){int(wait_port)}$'; then
    echo "[{host}] port {int(wait_port)} READY"
    exit 0
  fi
  sleep 1
done
echo "[{host}] ERROR: port {int(wait_port)} timed out" >&2
exit 1
"""
        run_ssh(host, wait_script, check=True)


def start_tunnel(host: str, remote_port: int, local_port: int) -> None:
    TUNNEL_PID_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ssh",
        "-N",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=30",
        "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
        host,
    ]
    creationflags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creationflags)
    pid_file = TUNNEL_PID_DIR / f"tunnel-{local_port}.pid"
    pid_file.write_text(str(proc.pid), encoding="utf-8")
    time.sleep(0.6)
    if proc.poll() is not None:
        pid_file.unlink(missing_ok=True)
        raise RuntimeError(f"SSH tunnel failed: 127.0.0.1:{local_port} -> {host}:{remote_port}")
    print(f"[tunnel] 127.0.0.1:{local_port} -> {host}:127.0.0.1:{remote_port} (pid={proc.pid})")


def show_status() -> None:
    for host in ("5070", "3060"):
        print(f"=== {host} ===")
        res = run_ssh(
            host,
            "nvidia-smi --query-gpu=name,memory.used,memory.total,temperature.gpu,power.draw --format=csv,noheader\n"
            "free -h | awk 'NR==2{print \"RAM: \" $3 \" / \" $2 \" (avail \" $7 \")\"}'\n"
            "if command -v tmux >/dev/null 2>&1; then tmux ls 2>/dev/null || echo 'tmux: (none)'; else echo 'tmux: not installed'; fi\n",
            check=False,
        )
        if res.returncode != 0:
            print(f"[{host}] SSH status check failed (rc={res.returncode})")
    print("=== 3060 gpu-guard ===")
    run_ssh("3060", "python3 ~/gpu-guard.py status", check=False)


def main() -> int:
    ap = argparse.ArgumentParser(description="255 Cockpit Profile Launcher")
    ap.add_argument("profile", nargs="?", help="Profile name from profiles.toml")
    ap.add_argument("--list", action="store_true", help="List available profiles")
    ap.add_argument("--status", action="store_true", help="Show 5070/3060 live status")
    ap.add_argument("--stop-tunnels", action="store_true", help="Stop local SSH tunnels")
    ap.add_argument("--force", action="store_true", help="Pass --force to 3060 gpu-guard.py")
    args = ap.parse_args()

    cfg = tomllib.loads(PROFILES_PATH.read_text(encoding="utf-8"))
    settings = cfg.get("settings", {})
    profiles = cfg.get("profiles", {})

    if args.status:
        show_status()
        return 0
    if args.stop_tunnels:
        stop_local_tunnels()
        print("[tunnel] stopped all local tunnels")
        return 0
    if args.list or not args.profile:
        print("Available profiles:")
        for name, p in profiles.items():
            print(f"  - {name:18s} {p.get('desc', '')}")
        if not args.profile:
            return 0

    if args.profile not in profiles:
        print(f"Unknown profile: {args.profile}", file=sys.stderr)
        return 1

    p = profiles[args.profile]
    print(f"=== Switching to profile: {args.profile} ===")
    print(f"    {p.get('desc', '')}")

    stop_local_tunnels()

    # 1. Clean up requested tmux sessions
    kill_remote_sessions("5070", p.get("kill_sessions_5070", []))
    kill_remote_sessions("3060", p.get("kill_sessions_3060", []))

    # 2. Run 3060 gpu-guard if configured
    guard_action = p.get("gpu_guard_3060")
    if guard_action:
        rc = run_gpu_guard_3060(guard_action, args.force)
        if rc != 0:
            return rc

    # 3. VRAM guard on hosts that will start steps
    max_mib = int(settings.get("vram_safe_mib", 500))
    vram_timeout = int(settings.get("vram_wait_timeout_s", 30))
    target_hosts = sorted({step["host"] for step in p.get("steps", [])})
    for h in target_hosts:
        if not wait_vram_clear(h, max_mib, vram_timeout):
            print(f"[{h}] WARNING: VRAM did not drop below {max_mib} MiB within {vram_timeout}s", file=sys.stderr)
            return 3

    # 4. Launch steps in declared order (Tail first!)
    port_timeout = int(settings.get("port_wait_timeout_s", 90))
    for step in p.get("steps", []):
        start_remote_step(step["host"], step["session"], step["cmd"], step.get("wait_port"), port_timeout)

    # 5. Establish SSH tunnels
    for t in p.get("tunnels", []):
        start_tunnel(t["host"], int(t["remote"]), int(t["local"]))

    print(f"=== Profile '{args.profile}' READY ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
