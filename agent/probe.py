#!/usr/bin/env python3
"""Read-only hardware probe for one machine. Prints JSON and changes nothing.

For a second PC: run it there, or `ssh <alias> python3 - < agent/probe.py > .sidecar/back.json`.
The output holds local paths, so keep it in .sidecar/ (git-ignored).
"""
import argparse
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys


def run(*command) -> str:
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def parse_nvidia_smi(out: str) -> list[dict]:
    gpus = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 5:
            continue
        try:
            gpus.append({"name": parts[0], "vram_total_mib": int(float(parts[1])),
                         "vram_used_mib": int(float(parts[2])), "compute_cap": parts[3], "driver": parts[4]})
        except ValueError:
            continue
    return gpus


def ram_total_gb() -> float:
    if os.name == "nt":
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                (n, ctypes.c_ulonglong) for n in ("total", "avail", "tpage", "apage", "tvirt", "avirt", "aext")]

        status = Status(length=ctypes.sizeof(Status))
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return round(status.total / 1024 ** 3, 1) if ok else 0.0
    try:
        found = re.search(r"MemTotal:\s+(\d+)", pathlib.Path("/proc/meminfo").read_text())
        return round(int(found.group(1)) / 1024 ** 2, 1) if found else 0.0
    except OSError:
        return 0.0


def disk_free_gb(path: pathlib.Path) -> float:
    while not path.exists() and path.parent != path:
        path = path.parent
    return round(shutil.disk_usage(path).free / 1024 ** 3, 1)


def nic_speeds_mbps() -> list[int]:
    speeds = []
    for nic in pathlib.Path("/sys/class/net").glob("*"):
        if not (nic / "device").exists():
            continue
        try:
            speed = int((nic / "speed").read_text())
        except (OSError, ValueError):
            continue
        if speed > 0:
            speeds.append(speed)
    return sorted(speeds, reverse=True)


def tool_version(*command, pattern=r"(\d+\.\d+(?:\.\d+)?)") -> str:
    found = re.search(pattern, run(*command))
    return found.group(1) if found else ""


def probe(name: str, disk_dir: pathlib.Path) -> dict:
    gpus = parse_nvidia_smi(run("nvidia-smi", "--query-gpu=name,memory.total,memory.used,compute_cap,driver_version",
                                "--format=csv,noheader,nounits"))
    script = pathlib.Path(globals().get("__file__", "<stdin>"))
    machine = platform.machine().lower()
    return {
        "schema_version": 1,
        "name": name,
        "os": platform.system().lower(),
        "arch": "arm64" if machine.startswith(("arm", "aarch64")) else "x64",
        "python": platform.python_version(),
        "glibc": platform.libc_ver()[1] if platform.system() == "Linux" else "",
        "gpus": gpus,
        "ram_total_gb": ram_total_gb(),
        "disk_free_gb": disk_free_gb(disk_dir),
        "nics_mbps": nic_speeds_mbps(),
        "tools": {"nvcc": tool_version("nvcc", "--version", pattern=r"release (\d+\.\d+)"),
                  "gcc": tool_version("gcc", "-dumpfullversion"), "cmake": tool_version("cmake", "--version"),
                  "git": tool_version("git", "--version"), "uv": tool_version("uv", "--version")},
        "oomd_active": run("systemctl", "is-active", "systemd-oomd").strip() == "active",
        "home": str(pathlib.Path.home()),
        "repo": str(script.resolve().parent.parent) if script.is_file() else "",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", default="local", help="label for this machine (an SSH alias for a second PC)")
    parser.add_argument("--dir", default="~", help="where engines and weights will go")
    parser.add_argument("--out", default="", help="also write the JSON here")
    args = parser.parse_args()
    text = json.dumps(probe(args.name, pathlib.Path(args.dir).expanduser()), indent=2) + "\n"
    if args.out:
        out = pathlib.Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
