#!/usr/bin/env python3
"""One-stop interactive cluster mode launcher for 255."""
from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
LAUNCH_PY = os.path.join(ROOT, "launch.py")
VOICE_START = os.path.join(ROOT, "start.cmd")
DEFAULT_WS = os.path.join(os.path.expanduser("~"), "OpenCode")

MENU = [
    ("1", "basalt_5070_comfy_3060", "5070 Basalt Qwen4 + 3060 ComfyUI 生图", True),
    ("2", "basalt_5070_solo",       "单机 5070 Basalt Qwen4-35B-A3B (256K/NVFP4)", True),
    ("3", "media_comfyui",          "单机 3060 ComfyUI 生图/视频 (Qwen-Image / LTX)", True),
    ("4", "qwen4_3060_solo",        "单机 3060 PolyStrata Qwen4-35B-A3B (256K)", True),
    ("5", "media_yue2",             "单机 3060 YuE2-Studio 音乐生成", True),
    ("6", "dual_maya",              "DUAL 5070+3060 Project Maya (DS4)", False),
    ("7", "dual_qwen38",            "DUAL 5070+3060 Qwen 3.8 Flash", False),
    ("8", "solo_5070_mistral5",     "单机 5070 Mistral 5 Nano", False),
    ("0", "idle",                   "全部停止 / 显存归零", True),
]


def show_banner() -> None:
    print("=" * 68)
    print("  255 集群一站式启动菜单  (5070: 10.77.0.1 | 3060: 10.77.0.2)")
    print("=" * 68)
    subprocess.run([sys.executable, LAUNCH_PY, "--status"], check=False)
    print("-" * 68)
    for key, _prof, label, ready in MENU:
        tag = "[可用]" if ready else "[预留]"
        print(f"  [{key}] {tag} {label}")
    print("  [s] 刷新双机状态    [c] 直接打开 Voice-Cockpit    [q] 退出")
    print("-" * 68)


def run_profile(prof: str) -> int:
    print(f"\n>>> 正在切换至: {prof} ...\n")
    res = subprocess.run([sys.executable, LAUNCH_PY, prof], check=False)
    return res.returncode


def open_cockpit() -> None:
    print(f"\n>>> 正在启动 Voice-Cockpit ({DEFAULT_WS}) ...")
    subprocess.Popen(["cmd", "/c", VOICE_START, "-RootDir", DEFAULT_WS])


def main() -> int:
    while True:
        os.system("cls" if os.name == "nt" else "clear")
        show_banner()
        choice = input("\n请选择编号并回车: ").strip().lower()
        if choice == "q":
            return 0
        if choice == "s":
            continue
        if choice == "c":
            open_cockpit()
            input("\n已拉起 Voice-Cockpit，按回车返回菜单...")
            continue

        matched = [item for item in MENU if item[0] == choice]
        if not matched:
            input("无效选项，按回车重试...")
            continue
        _k, prof, label, ready = matched[0]
        if not ready:
            input(f"\n[{label}] 目前为预留项，后续补齐。按回车返回...")
            continue
        rc = run_profile(prof)
        if rc == 0 and prof in ("basalt_5070_comfy_3060", "basalt_5070_solo", "qwen4_3060_solo"):
            ans = input("\n服务已就绪！是否顺手打开 Voice-Cockpit (C:\\Work\\OpenCode)? [Y/n]: ").strip().lower()
            if ans in ("", "y", "yes"):
                open_cockpit()
        input("\n按回车返回菜单...")


if __name__ == "__main__":
    raise SystemExit(main())
