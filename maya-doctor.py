"""Dual-PC hardware, Ethernet bridge, PCIe lane, and pack diagnostics for Project Maya.

Usage:
  python maya-doctor.py
  python maya-doctor.py --config .local/maya-dual.json --json
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from maya_dual_config import load_maya_config, peer_is_linux, peer_join, peer_path, ssh_base_cmd


def _run_ps_local(ps_code: str, timeout: int = 15) -> str:
    full = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8\n$ProgressPreference='SilentlyContinue'\n$ErrorActionPreference='SilentlyContinue'\n" + ps_code + "\n"
    b64 = base64.b64encode(full.encode("utf-16-le")).decode("ascii")
    return subprocess.check_output(
        ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", b64],
        text=True, encoding="utf-8", errors="replace", timeout=timeout, stderr=subprocess.DEVNULL,
    )


def _run_ps_remote(cfg: dict[str, Any], ps_code: str, timeout: int = 20) -> str:
    full = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8\n$ProgressPreference='SilentlyContinue'\n$ErrorActionPreference='SilentlyContinue'\n" + ps_code + "\n"
    b64 = base64.b64encode(full.encode("utf-16-le")).decode("ascii")
    return subprocess.check_output(
        ssh_base_cmd(cfg, connect_timeout=6) + [f"powershell -NoLogo -NoProfile -NonInteractive -EncodedCommand {b64}"],
        text=True, encoding="utf-8", errors="replace", timeout=timeout, stderr=subprocess.DEVNULL,
    )


def _check_nics(ps_runner) -> list[dict[str, Any]]:
    ps = (
        "$out = @(); "
        "foreach ($a in (Get-NetAdapter | Where-Object { $_.Status -eq 'Up' })) { "
        "  $wol = (Get-NetAdapterAdvancedProperty -Name $a.Name -RegistryKeyword 'WolShutdownLinkSpeed' -ErrorAction SilentlyContinue).DisplayValue; "
        "  $out += [PSCustomObject]@{ name=$a.Name; desc=$a.InterfaceDescription; speed=$a.LinkSpeed; wol=$wol } "
        "}; "
        "$out | ConvertTo-Json -Compress"
    )
    raw = ps_runner(ps).strip()
    if not raw:
        return []
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, list) else [parsed]


def _check_nics_linux(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    py = (
        "import json, os\n"
        "out = []\n"
        "for name in sorted(os.listdir('/sys/class/net')):\n"
        "    if name == 'lo': continue\n"
        "    try:\n"
        "        st = open(f'/sys/class/net/{name}/operstate').read().strip()\n"
        "    except Exception:\n"
        "        continue\n"
        "    if st != 'up': continue\n"
        "    try:\n"
        "        spd = int(open(f'/sys/class/net/{name}/speed').read().strip())\n"
        "        s = f'{spd // 1000} Gbps' if spd >= 1000 and spd % 1000 == 0 else (f'{spd} Mbps' if spd > 0 else 'unknown')\n"
        "    except Exception:\n"
        "        s = 'unknown'\n"
        "    out.append({'name': name, 'desc': 'Linux NIC', 'speed': s, 'wol': ''})\n"
        "print(json.dumps(out))\n"
    )
    b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
    raw = subprocess.check_output(
        ssh_base_cmd(cfg, connect_timeout=6) + [f"python3 -c 'import base64; exec(base64.b64decode(\"{b64}\").decode())'"],
        text=True, encoding="utf-8", errors="replace", timeout=15, stderr=subprocess.DEVNULL,
    ).strip()
    return json.loads(raw) if raw else []


def _check_gpu(cmd_prefix: list[str]) -> dict[str, Any]:
    cmd = cmd_prefix + [
        "nvidia-smi --query-gpu=name,memory.total,memory.free,pstate,pcie.link.gen.max,pcie.link.gen.current,pcie.link.width.max,pcie.link.width.current --format=csv,noheader"
    ]
    if not cmd_prefix:
        raw = subprocess.check_output(cmd[0], shell=True, text=True, encoding="utf-8", errors="replace", timeout=10).strip()
    else:
        raw = subprocess.check_output(cmd, text=True, encoding="utf-8", errors="replace", timeout=10).strip()
    first = raw.splitlines()[0] if raw else ""
    parts = [p.strip() for p in first.split(",")]
    if len(parts) < 8:
        return {"raw": raw}
    return {
        "name": parts[0],
        "vram_total": parts[1],
        "vram_free": parts[2],
        "pstate": parts[3],
        "pcie_gen_max": parts[4],
        "pcie_gen_cur": parts[5],
        "pcie_width_max": parts[6],
        "pcie_width_cur": parts[7],
    }


def _check_pack_info(exe: str, pack_dir: str, cuda_path: str | None = None, ssh_prefix: list[str] | None = None, peer_linux: bool = False) -> dict[str, Any]:
    if ssh_prefix is None:
        env = dict(os.environ)
        if cuda_path:
            cp = cuda_path.replace("/", "\\")
            env["PATH"] = rf"{cp}\bin;{cp}\bin\x64;" + env.get("PATH", "")
        out = subprocess.check_output(
            [exe, "--pack", pack_dir.replace("/", "\\"), "--pack-info"],
            env=env, text=True, encoding="utf-8", errors="replace", timeout=30, stderr=subprocess.STDOUT,
        )
    else:
        r_exe = peer_path(exe, peer_linux)
        r_pack = peer_path(pack_dir, peer_linux)
        cmd = f'"{r_exe}" --pack "{r_pack}" --pack-info'
        out = subprocess.check_output(
            ssh_prefix + [cmd], text=True, encoding="utf-8", errors="replace", timeout=30, stderr=subprocess.STDOUT,
        )
    ok = "pack-info: the pack can load" in out
    summary = {}
    for l in out.splitlines():
        ls = l.strip()
        if "trunk's" in ls:
            summary["experts"] = ls
        elif ls.startswith("Engram:"):
            summary["engram"] = ls
        elif ls.startswith("drafter:"):
            summary["drafter"] = ls
        elif ls.startswith("files:"):
            summary["files"] = ls
    return {"ok": ok, **summary}


def _check_lane_file_local(pack_dir: str) -> str:
    p = Path(pack_dir) / "lane-times.txt"
    if not p.is_file():
        return "missing (will calibrate on next start)"
    txt = p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"\|\s*lane\s+(\S+)", txt)
    return f"lane={m.group(1)}" if m else "present"


def _check_lane_file_remote(cfg: dict[str, Any], pack_dir: str) -> str:
    is_linux = peer_is_linux(cfg)
    p = peer_join(pack_dir, "lane-times.txt", is_linux)
    try:
        if is_linux:
            raw = subprocess.check_output(
                ssh_base_cmd(cfg, connect_timeout=6) + [f'if [ -f "{p}" ]; then cat "{p}"; else echo __MISSING__; fi'],
                text=True, encoding="utf-8", errors="replace", timeout=15, stderr=subprocess.DEVNULL,
            )
        else:
            raw = _run_ps_remote(cfg, f"if (Test-Path '{p}') {{ Get-Content '{p}' }} else {{ '__MISSING__' }}")
    except Exception as exc:
        return f"error: {exc}"
    if "__MISSING__" in raw:
        return "missing (will calibrate on next start)"
    m = re.search(r"\|\s*lane\s+(\S+)", raw)
    return f"lane={m.group(1)}" if m else "present"


def run_doctor(cfg: dict[str, Any], cfg_file: Path) -> dict[str, Any]:
    host = cfg["host"]
    peer = cfg["peer"]
    findings: list[dict[str, str]] = []

    def add(level: str, area: str, msg: str) -> None:
        findings.append({"level": level, "area": area, "message": msg})

    # 1. Local NICs
    host_nics = _check_nics(_run_ps_local)
    for n in host_nics:
        spd = str(n.get("speed") or "")
        wol = str(n.get("wol") or "")
        if "100 Mbps" in spd or "10 Mbps" in spd:
            add("WARN", "host.nic", f"{n['name']} ({n['desc']}) negotiated at {spd} — check Ethernet cable/plug!")
        else:
            add("OK", "host.nic", f"{n['name']} = {spd}")
        if "10 Mbps" in wol or "100 Mbps" in wol:
            add("WARN", "host.nic", f"{n['name']} WolShutdownLinkSpeed='{wol}' (recommend '不降速' / Not Speed Down)")

    # 2. SSH + Link RTT
    t0 = time.perf_counter()
    ssh_ok = False
    try:
        echo = subprocess.check_output(ssh_base_cmd(cfg, connect_timeout=5) + ["echo MAYA_SSH_OK"],
                                       text=True, encoding="utf-8", errors="replace", timeout=8).strip()
        ssh_ok = "MAYA_SSH_OK" in echo
        rtt_ms = (time.perf_counter() - t0) * 1000.0
        add("OK" if ssh_ok else "FAIL", "link.ssh", f"SSH to {peer['link_ip']} ok={ssh_ok} (cmd round-trip {rtt_ms:.0f} ms)")
    except Exception as exc:
        add("FAIL", "link.ssh", f"Cannot SSH to {peer['link_ip']}: {exc}")

    # 3. Peer NICs
    peer_nics: list[dict[str, Any]] = []
    if ssh_ok:
        try:
            peer_nics = _check_nics_linux(cfg) if peer_is_linux(cfg) else _check_nics(lambda code: _run_ps_remote(cfg, code))
            for n in peer_nics:
                spd = str(n.get("speed") or "")
                if "100 Mbps" in spd or "10 Mbps" in spd:
                    add("WARN", "peer.nic", f"{n['name']} negotiated at {spd} — check Ethernet cable!")
                else:
                    add("OK", "peer.nic", f"{n['name']} = {spd}")
        except Exception as exc:
            add("WARN", "peer.nic", f"Could not inspect peer NICs: {exc}")

    # 4. GPUs & lane-times.txt
    host_gpu = _check_gpu([])
    host_lane = _check_lane_file_local(host["pack_dir"])
    add("OK", "host.gpu", f"{host_gpu.get('name')} | VRAM free {host_gpu.get('vram_free')}/{host_gpu.get('vram_total')} | PCIe Gen{host_gpu.get('pcie_gen_cur')}/{host_gpu.get('pcie_gen_max')} x{host_gpu.get('pcie_width_cur')} | {host_lane}")
    if "lane=off" in host_lane:
        add("WARN", "host.lane", "Host lane-times.txt has lane=off; delete it to re-calibrate if unexpected.")

    peer_gpu: dict[str, Any] = {}
    peer_lane = "?"
    if ssh_ok:
        try:
            peer_gpu = _check_gpu(ssh_base_cmd(cfg, connect_timeout=6))
            peer_lane = _check_lane_file_remote(cfg, peer.get("pack_dir") or host["pack_dir"])
            lvl = "WARN" if "lane=off" in peer_lane else "OK"
            add(lvl, "peer.gpu", f"{peer_gpu.get('name')} | VRAM free {peer_gpu.get('vram_free')}/{peer_gpu.get('vram_total')} | PCIe Gen{peer_gpu.get('pcie_gen_cur')}/{peer_gpu.get('pcie_gen_max')} x{peer_gpu.get('pcie_width_cur')} | {peer_lane}")
            if "lane=off" in peer_lane:
                add("WARN", "peer.lane", "Peer lane-times.txt has lane=off (often caused by P8 idle calibration); delete lane-times.txt on peer to re-enable PCIe streaming.")
        except Exception as exc:
            add("WARN", "peer.gpu", f"Could not query peer GPU: {exc}")

    # 5. Pack verification on both ends
    host_pack = {}
    try:
        host_pack = _check_pack_info(host["exe"], host["pack_dir"], cuda_path=host.get("cuda_path"))
        add("OK" if host_pack.get("ok") else "FAIL", "host.pack", f"ok={host_pack.get('ok')} | {host_pack.get('experts', '')} | {host_pack.get('engram', '')}")
    except Exception as exc:
        add("FAIL", "host.pack", f"Host --pack-info failed: {exc}")

    peer_pack = {}
    if ssh_ok:
        try:
            peer_pack = _check_pack_info(
                peer["exe"],
                peer.get("pack_dir") or host["pack_dir"],
                ssh_prefix=ssh_base_cmd(cfg, connect_timeout=8),
                peer_linux=peer_is_linux(cfg),
            )
            add("OK" if peer_pack.get("ok") else "FAIL", "peer.pack", f"ok={peer_pack.get('ok')} | {peer_pack.get('experts', '')} | {peer_pack.get('engram', '')}")
            if host_pack.get("experts") and peer_pack.get("experts") and host_pack["experts"] != peer_pack["experts"]:
                add("FAIL", "pack.parity", "Host and peer expert layouts do NOT match! Run maya-sync.py.")
            elif host_pack.get("ok") and peer_pack.get("ok"):
                add("OK", "pack.parity", "Host and peer packs match.")
        except Exception as exc:
            add("FAIL", "peer.pack", f"Peer --pack-info failed: {exc}")

    return {
        "config": str(cfg_file),
        "scheme": cfg.get("scheme", "A"),
        "front_layers": cfg.get("front_layers", 11),
        "findings": findings,
        "summary": {
            "ok": sum(1 for f in findings if f["level"] == "OK"),
            "warn": sum(1 for f in findings if f["level"] == "WARN"),
            "fail": sum(1 for f in findings if f["level"] == "FAIL"),
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Project Maya Dual-PC hardware, bridge, and pack doctor")
    ap.add_argument("--config", help="Path to maya-dual.json (default: .local/maya-dual.json)")
    ap.add_argument("--json", action="store_true", help="Output JSON report")
    args = ap.parse_args()

    cfg, cfg_file = load_maya_config(args.config)
    report = run_doctor(cfg, cfg_file)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"=== Maya Dual-PC Doctor ({cfg_file}) ===")
        for f in report["findings"]:
            print(f"[{f['level']:4s}] {f['area']:12s} | {f['message']}")
        s = report["summary"]
        print(f"=== Summary: OK={s['ok']}  WARN={s['warn']}  FAIL={s['fail']} ===")
    return 1 if report["summary"]["fail"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
