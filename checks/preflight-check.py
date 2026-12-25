#!/usr/bin/env python3
"""Runnable multi-host preflight diagnostic & inference strategy matcher for Strata-Tunnel v1.0+.

100% Python stdlib, zero external dependencies. Works on Windows or Linux controllers,
probing local or SSH Linux compute nodes, surfacing real compilation/runtime pitfalls
(CUDA < 13, GCC 15 lambda/host-compiler traps, systemd-oomd cold-start throttling,
100Mbps NIC drops, low NVMe/root space), and recommending the best inference strategies.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any


REMOTE_PROBE_BASH = r"""
echo "===HOST==="
uname -srm
echo "===GPU==="
nvidia-smi --query-gpu=name,driver_version,compute_cap,memory.used,memory.total,pcie.link.gen.current,pcie.link.width.current --format=csv,noheader,nounits 2>/dev/null || echo "NO_GPU"
echo "===RAM==="
free -m | awk 'NR==2{print $2","$3","$7}'
echo "===DISK==="
df -Pm / 2>/dev/null | awk 'NR==2{print $1","$2","$4","$5}'
echo "===TOOLS==="
nvcc_v=$(command -v nvcc >/dev/null 2>&1 && nvcc --version | grep -oE 'release [0-9]+\.[0-9]+' | head -n1 || ([ -x /usr/local/cuda/bin/nvcc ] && /usr/local/cuda/bin/nvcc --version | grep -oE 'release [0-9]+\.[0-9]+' | head -n1) || echo "none")
gpp_v=$(command -v g++ >/dev/null 2>&1 && g++ -dumpversion 2>/dev/null || echo "none")
cmake_v=$(command -v cmake >/dev/null 2>&1 && cmake --version | head -n1 | awk '{print $3}' || echo "none")
ninja_v=$(command -v ninja >/dev/null 2>&1 && ninja --version || echo "none")
tmux_v=$(command -v tmux >/dev/null 2>&1 && tmux -V || echo "none")
oomd=$(systemctl is-active systemd-oomd 2>/dev/null || echo "inactive")
echo "nvcc=$nvcc_v"
echo "gpp=$gpp_v"
echo "cmake=$cmake_v"
echo "ninja=$ninja_v"
echo "tmux=$tmux_v"
echo "oomd=$oomd"
echo "===NICS==="
for nic in /sys/class/net/*; do
  n=$(basename "$nic")
  [ "$n" = "lo" ] && continue
  st=$(cat "$nic/operstate" 2>/dev/null || echo "unknown")
  [ "$st" != "up" ] && continue
  spd=$(cat "$nic/speed" 2>/dev/null || echo "-1")
  mtu=$(cat "$nic/mtu" 2>/dev/null || echo "0")
  echo "$n,$spd,$mtu"
done
"""


def _parse_probe_output(raw: str, label: str, ssh_rtt_ms: float | None = None) -> dict[str, Any]:
    sections: dict[str, list[str]] = {}
    cur = ""
    for ln in raw.splitlines():
        s = ln.strip()
        if s.startswith("===") and s.endswith("==="):
            cur = s.strip("=")
            sections[cur] = []
        elif cur and s:
            sections[cur].append(s)

    gpu_info: dict[str, Any] = {"present": False}
    gpu_lines = sections.get("GPU", [])
    if gpu_lines and gpu_lines[0] != "NO_GPU":
        parts = [x.strip() for x in gpu_lines[0].split(",")]
        if len(parts) >= 7:
            cap = parts[2]
            sm = "sm_" + cap.replace(".", "") if re.fullmatch(r"\d+\.\d+", cap) else ""
            gpu_info = {
                "present": True,
                "name": parts[0],
                "driver": parts[1],
                "compute_cap": cap,
                "sm": sm,
                "vram_used_mib": int(float(parts[3])),
                "vram_total_mib": int(float(parts[4])),
                "vram_free_mib": max(0, int(float(parts[4])) - int(float(parts[3]))),
                "pcie": f"Gen{parts[5]} x{parts[6]}",
            }

    ram_total_gib, ram_avail_gib = 0.0, 0.0
    if sections.get("RAM"):
        rp = sections["RAM"][0].split(",")
        if len(rp) >= 3:
            ram_total_gib = round(int(rp[0]) / 1024.0, 1)
            ram_avail_gib = round(int(rp[2]) / 1024.0, 1)

    root_disk = {}
    if sections.get("DISK"):
        dp = sections["DISK"][0].split(",")
        if len(dp) >= 4:
            root_disk = {"dev": dp[0], "size_gib": round(int(dp[1]) / 1024.0, 1), "avail_gib": round(int(dp[2]) / 1024.0, 1), "use_pct": dp[3]}

    tools: dict[str, str] = {}
    for ln in sections.get("TOOLS", []):
        if "=" in ln:
            k, v = ln.split("=", 1)
            tools[k.strip()] = v.strip()

    nics = []
    for ln in sections.get("NICS", []):
        np_ = ln.split(",")
        if len(np_) >= 3:
            try:
                nics.append({"name": np_[0], "speed_mbps": int(np_[1]), "mtu": int(np_[2])})
            except ValueError:
                pass

    return {
        "label": label,
        "ok": True,
        "host": (sections.get("HOST") or [""])[0],
        "ssh_rtt_ms": ssh_rtt_ms,
        "gpu": gpu_info,
        "ram_total_gib": ram_total_gib,
        "ram_avail_gib": ram_avail_gib,
        "root_disk": root_disk,
        "tools": tools,
        "nics": nics,
    }


def probe_ssh_node(host: str, label: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        res = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host, "tr -d '\\r' | bash"],
            input=REMOTE_PROBE_BASH,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        rtt = round((time.perf_counter() - t0) * 1000.0, 1)
        if res.returncode != 0:
            return {"label": label, "ok": False, "error": (res.stderr or res.stdout or f"rc={res.returncode}").strip()[:200]}
        return _parse_probe_output(res.stdout, label=label, ssh_rtt_ms=rtt)
    except Exception as exc:
        return {"label": label, "ok": False, "error": str(exc)[:200]}


def probe_local_node(label: str = "local") -> dict[str, Any]:
    if os.name != "nt":
        res = subprocess.run(["bash"], input=REMOTE_PROBE_BASH, capture_output=True, text=True, timeout=10)
        return _parse_probe_output(res.stdout, label=label, ssh_rtt_ms=0.0)
    gpu: dict[str, Any] = {"present": False}
    if shutil.which("nvidia-smi"):
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,driver_version,compute_cap,memory.used,memory.total,pcie.link.gen.current,pcie.link.width.current", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode == 0 and r.stdout.strip():
            parts = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 7:
                cap = parts[2]
                gpu = {
                    "present": True, "name": parts[0], "driver": parts[1], "compute_cap": cap,
                    "sm": "sm_" + cap.replace(".", ""), "vram_used_mib": int(float(parts[3])),
                    "vram_total_mib": int(float(parts[4])), "vram_free_mib": max(0, int(float(parts[4])) - int(float(parts[3]))),
                    "pcie": f"Gen{parts[5]} x{parts[6]}",
                }
    nvcc_v = "none"
    if shutil.which("nvcc"):
        nr = subprocess.run(["nvcc", "--version"], capture_output=True, text=True, timeout=5)
        m = re.search(r"release\s+(\d+\.\d+)", nr.stdout)
        if m:
            nvcc_v = f"release {m.group(1)}"
    return {
        "label": label,
        "ok": True,
        "host": f"Windows ({os.name})",
        "ssh_rtt_ms": 0.0,
        "gpu": gpu,
        "ram_total_gib": 0.0,
        "ram_avail_gib": 0.0,
        "root_disk": {},
        "tools": {
            "nvcc": nvcc_v,
            "gpp": "msvc/cl",
            "cmake": "installed" if shutil.which("cmake") else "none",
            "ninja": "installed" if shutil.which("ninja") else "none",
            "tmux": "n/a",
            "oomd": "n/a",
        },
        "nics": [],
    }


def evaluate_checks_and_strategies(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    findings: list[dict[str, str]] = []

    def add(level: str, code: str, msg: str) -> None:
        findings.append({"level": level, "code": code, "message": msg})

    any_nvcc13 = False
    for n in nodes:
        lbl = n.get("label", "node")
        if not n.get("ok"):
            add("FAIL", f"{lbl}.ssh", f"Cannot reach {lbl}: {n.get('error', 'unknown')}")
            continue

        gpu = n.get("gpu") or {}
        if not gpu.get("present"):
            add("WARN", f"{lbl}.gpu", f"{lbl}: No NVIDIA GPU detected via nvidia-smi")
        else:
            add("OK", f"{lbl}.gpu", f"{lbl}: {gpu['name']} ({gpu.get('sm')}, {gpu['vram_used_mib']}/{gpu['vram_total_mib']} MiB, {gpu.get('pcie')})")
            if gpu.get("vram_used_mib", 0) > 600:
                add("WARN", f"{lbl}.vram_busy", f"{lbl}: {gpu['vram_used_mib']} MiB VRAM currently in use; stop background workloads before dual launch.")

        tools = n.get("tools") or {}
        nvcc_s = tools.get("nvcc", "none")
        m_nv = re.search(r"(\d+)\.(\d+)", nvcc_s)
        if m_nv:
            maj = int(m_nv.group(1))
            if maj >= 13:
                any_nvcc13 = True
                add("OK", f"{lbl}.nvcc", f"{lbl}: CUDA nvcc {m_nv.group(0)} supports cross-compiling sm_86 and sm_120.")
            else:
                add("WARN", f"{lbl}.nvcc", f"{lbl}: CUDA nvcc {m_nv.group(0)} < 13.0 (cannot target Blackwell sm_120).")

        gpp = tools.get("gpp", "none")
        m_gpp = re.match(r"^(\d+)", gpp)
        if m_gpp and int(m_gpp.group(1)) >= 15:
            add("WARN", f"{lbl}.gcc15", f"{lbl}: GCC {gpp} detected — watch for constexpr lambda capture bug in strata generate.cpp & pass -DCMAKE_CUDA_HOST_COMPILER=g++-13 if nvcc rejects GCC 15.")

        if tools.get("oomd") == "active":
            add("WARN", f"{lbl}.oomd", f"{lbl}: systemd-oomd is active — export STRATA_OOMD_PACER=0 STRATA_ENGINE_NICE=0 when running Strata v0.2.42+ to prevent 2-minute cold-start pauses.")

        nics = n.get("nics") or []
        if nics:
            max_spd = max((x.get("speed_mbps", -1) for x in nics), default=-1)
            if 0 < max_spd <= 100:
                add("FAIL", f"{lbl}.nic", f"{lbl}: Max link speed dropped to {max_spd} Mbps! Check cable/EEE settings.")
            elif max_spd >= 2500:
                add("OK", f"{lbl}.nic", f"{lbl}: High-speed link detected ({max_spd} Mbps).")
            elif max_spd > 0:
                add("WARN", f"{lbl}.nic", f"{lbl}: Max link speed is {max_spd} Mbps (dual layer-split works best on >=2.5GbE/5GbE; prefer decoupled strategies on 1GbE).")

        rd = n.get("root_disk") or {}
        if rd and rd.get("avail_gib", 999) < 15:
            add("WARN", f"{lbl}.disk", f"{lbl}: Low root '/' free space ({rd['avail_gib']} GiB). Keep models/engines/caches on NVMe data mounts.")

    if not any_nvcc13:
        add("INFO", "cluster.nvcc", "No CUDA 13+ nvcc detected on probed nodes (fine if running prebuilt releases; required only when compiling custom patches).")

    # Strategy Matcher
    ok_gpus = [n for n in nodes if n.get("ok") and (n.get("gpu") or {}).get("present")]
    strategies: list[dict[str, str]] = []
    if len(ok_gpus) >= 2:
        h, t = ok_gpus[0], ok_gpus[1]
        hv = h["gpu"]["vram_total_mib"]
        tv = t["gpu"]["vram_total_mib"]
        hr = h.get("ram_total_gib", 0.0)
        tr = t.get("ram_total_gib", 0.0)
        fast_link = any(x.get("speed_mbps", 0) >= 2500 for x in (h.get("nics") or []) + (t.get("nics") or []))

        strategies.append({
            "name": "Solo Head Fast Path + Worker Media/Tools (Basalt / Strata + ComfyUI/Blender)",
            "fit": "RECOMMENDED_DAILY",
            "reason": f"Head ({hv} MiB) runs 35B–95B MoE at peak speed (zero network hop) while Worker ({tv} MiB) stays 100% free for image/video/3D.",
        })
        if hv >= 11000 and tv >= 11000 and fast_link:
            strategies.append({
                "name": "Dual Layer-Split RPC + CPU Vision (llama.cpp Muse-1.5 256K / Strata-Tunnel Qwen3.8)",
                "fit": "RECOMMENDED_DUAL",
                "reason": f"Combined {hv + tv} MiB VRAM over >=2.5GbE supports full 256K Q8_0 KV + DFlash drafting; keep mmproj on CPU (--no-mmproj-offload) for 0 VRAM cost.",
            })
        if hr >= 48 and hv >= 11000:
            strategies.append({
                "name": "Decoupled Dual-PC (Head 95B MoE in RAM+VRAM + Worker Dedicated Vision RPC0)",
                "fit": "HIGH_FIT",
                "reason": f"Head has {hr} GiB RAM — avoids cross-link expert thrashing while offloading heavy BF16 vision encoder to Worker.",
            })
        if hv >= 11000 and tv >= 11000 and hr >= 48 and tr >= 24:
            strategies.append({
                "name": "Project Maya Dual Part/Front (DeepSeek-V4.1-Flash 128K)",
                "fit": "SUPPORTED",
                "reason": "Dual-host native Part/Front TCP split with NVMe expert streaming and Engram separation.",
            })
    elif len(ok_gpus) == 1:
        v = ok_gpus[0]["gpu"]["vram_total_mib"]
        strategies.append({
            "name": "Single-GPU High-Speed Inference (Basalt NVFP4 / Strata Ultra / llama.cpp IQ2_XXS)",
            "fit": "RECOMMENDED_SOLO",
            "reason": f"Single {v} MiB GPU detected — use NVFP4/q4_0 KV + CPU vision offload to maximize context up to 256K.",
        })
    else:
        strategies.append({
            "name": "Controller-Only Mode",
            "fit": "INFO",
            "reason": "Pass --head <ssh_alias> --tail <ssh_alias> to probe remote Linux GPU hosts.",
        })

    summary = {
        "OK": sum(1 for f in findings if f["level"] == "OK"),
        "WARN": sum(1 for f in findings if f["level"] == "WARN"),
        "FAIL": sum(1 for f in findings if f["level"] == "FAIL"),
    }
    return {"summary": summary, "findings": findings, "strategies": strategies}


def check_local_ports(ports: tuple[int, ...] = (18080, 18188, 8080, 50052, 55009)) -> dict[int, bool]:
    out: dict[int, bool] = {}
    for p in ports:
        try:
            with socket.create_connection(("127.0.0.1", p), timeout=0.25):
                out[p] = True
        except OSError:
            out[p] = False
    return out


def make_simulated_nodes() -> list[dict[str, Any]]:
    return [
        {
            "label": "head",
            "ok": True,
            "host": "Linux 7.0 x86_64 (simulated)",
            "ssh_rtt_ms": 0.4,
            "gpu": {"present": True, "name": "Simulated 12GB Blackwell GPU", "driver": "620.00", "compute_cap": "12.0", "sm": "sm_120", "vram_used_mib": 0, "vram_total_mib": 12227, "vram_free_mib": 12227, "pcie": "Gen4 x16"},
            "ram_total_gib": 60.0,
            "ram_avail_gib": 56.0,
            "root_disk": {"dev": "/dev/sda2", "size_gib": 233.0, "avail_gib": 200.0, "use_pct": "14%"},
            "tools": {"nvcc": "none", "gpp": "15.2.0", "cmake": "3.31.0", "ninja": "1.12.1", "tmux": "tmux 3.5a", "oomd": "active"},
            "nics": [{"name": "enp5s0", "speed_mbps": 5000, "mtu": 1500}],
        },
        {
            "label": "tail",
            "ok": True,
            "host": "Linux 7.0 x86_64 (simulated)",
            "ssh_rtt_ms": 0.5,
            "gpu": {"present": True, "name": "Simulated 12GB Ampere GPU", "driver": "620.00", "compute_cap": "8.6", "sm": "sm_86", "vram_used_mib": 1, "vram_total_mib": 12288, "vram_free_mib": 12287, "pcie": "Gen4 x16"},
            "ram_total_gib": 29.0,
            "ram_avail_gib": 27.0,
            "root_disk": {"dev": "/dev/nvme0n1p2", "size_gib": 915.0, "avail_gib": 180.0, "use_pct": "80%"},
            "tools": {"nvcc": "release 13.5", "gpp": "15.2.0", "cmake": "3.31.0", "ninja": "1.12.1", "tmux": "tmux 3.5a", "oomd": "inactive"},
            "nics": [{"name": "enp3s0", "speed_mbps": 5000, "mtu": 1500}],
        },
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Strata-Tunnel v1.0 Runnable Preflight Checker & Strategy Matcher")
    ap.add_argument("--head", default="", help="Head node SSH alias (or 'local')")
    ap.add_argument("--tail", default="", help="Optional Tail/Worker node SSH alias")
    ap.add_argument("--local-only", action="store_true", help="Probe local host only")
    ap.add_argument("--simulate", action="store_true", help="Run with synthetic dual-12GB 5GbE nodes (for CI/testing)")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON (ideal for AI assistants)")
    args = ap.parse_args(argv)

    if args.simulate:
        nodes = make_simulated_nodes()
    elif args.local_only or (not args.head and not args.tail):
        nodes = [probe_local_node("local")]
    else:
        targets: list[tuple[str, str]] = []
        if args.head:
            targets.append(("head", args.head))
        if args.tail:
            targets.append(("tail", args.tail))
        with ThreadPoolExecutor(max_workers=len(targets)) as ex:
            futs = [
                ex.submit(probe_local_node, lbl) if host.lower() == "local" else ex.submit(probe_ssh_node, host, lbl)
                for lbl, host in targets
            ]
            nodes = [f.result() for f in futs]

    eval_out = evaluate_checks_and_strategies(nodes)
    ports = check_local_ports()
    report = {"nodes": nodes, "local_ports_listening": ports, **eval_out}

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if eval_out["summary"]["FAIL"] > 0 else 0

    print("=== Strata-Tunnel Preflight Check ===")
    for f in eval_out["findings"]:
        print(f"  [{f['level']:4s}] {f['code']:16s} {f['message']}")
    print("\n=== Recommended Inference Strategies ===")
    for st in eval_out["strategies"]:
        print(f"  * [{st['fit']}] {st['name']}")
        print(f"    -> {st['reason']}")
    s = eval_out["summary"]
    print(f"\nSummary: OK={s['OK']}  WARN={s['WARN']}  FAIL={s['FAIL']}")
    return 1 if s["FAIL"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
