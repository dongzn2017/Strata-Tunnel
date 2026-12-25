"""Local stdio shim representing peer Front (maya-ds4 --serve) for serve.server on primary host."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading

from maya_dual_config import load_maya_config, peer_is_linux, peer_join, peer_path


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            pass

    cfg, _ = load_maya_config(os.environ.get("MAYA_DUAL_CONFIG"))
    peer = cfg["peer"]
    is_linux = peer_is_linux(cfg)
    remote_host = f"{peer['ssh_user']}@{peer['link_ip']}"
    remote_py = peer_path(str(peer["python_exe"]), is_linux)
    default_work = "/home/user/maya-ds4" if is_linux else r"D:\Maya-ds4"
    remote_work = peer_path(str(peer.get("work_dir", default_work)), is_linux)
    remote_agent = peer_join(remote_work, "remote_front_agent.py", is_linux)
    default_exe = peer_join(remote_work, "maya-ds4" if is_linux else "maya-ds4.exe", is_linux)

    env_map = {
        "MAYA_MIXED_FRONT": os.environ.get("MAYA_DUAL_FRONT_LAYERS", str(cfg.get("front_layers", 11))),
        "DS4_STORE_ROOM_GB": os.environ.get("MAYA_PEER_STORE_ROOM_GB", str(peer.get("store_room_gb", 6))),
        "MAYA_MIXED_TRACE": os.environ.get("MAYA_MIXED_TRACE", "1"),
        "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
        "CUDA_VISIBLE_DEVICES": "0",
    }
    peer_skip = os.environ.get("MAYA_PEER_DISK_SKIP_W", str(peer.get("disk_skip_w", 0)))
    try:
        if float(peer_skip) > 0:
            env_map["MAYA_DS4_DISK_SKIP_W"] = f"{float(peer_skip):g}"
    except ValueError:
        pass
    for k in ("DS4_STORE_PIN", "DS4_STORE_PIN_GB", "MAYA_DS4_GRAPHS", "MAYA_DS4_LANE_PAR_QUANT", "DS4_STREAM_WIN"):
        v = os.environ.get(f"MAYA_PEER_{k}")
        if v:
            env_map[k] = str(v)

    payload = {
        "exe": peer_path(str(peer.get("exe", default_exe)), is_linux),
        "work_dir": remote_work,
        "args": sys.argv[1:],
        "env": env_map,
    }
    b64 = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")

    ssh_cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
    ]
    if peer.get("ssh_key"):
        ssh_cmd.extend(["-i", str(peer["ssh_key"])])
    ssh_cmd.extend([remote_host, f'"{remote_py}" -u "{remote_agent}" {b64}'])

    proc = subprocess.Popen(
        ssh_cmd,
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
        except Exception:
            pass
        finally:
            try:
                if proc.poll() is None and proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.terminate()

    t_out = threading.Thread(target=pump_out, args=(proc.stdout, sys.stdout), daemon=True)
    t_err = threading.Thread(target=pump_out, args=(proc.stderr, sys.stderr), daemon=True)
    t_in = threading.Thread(target=pump_in, daemon=True)
    t_out.start()
    t_err.start()
    t_in.start()

    try:
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
