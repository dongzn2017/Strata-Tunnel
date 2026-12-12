"""Automated layer-cut sweep & bottleneck profiler for Project Maya Dual-PC.

Tests candidate peer front-layer counts (e.g. 10,11,12,14), measures cold/warm decode tok/s,
extracts exact primary-host vs peer-host latency share and free VRAM, and recommends the best cut.

Usage:
  python maya-tune-cut.py --cuts 10,11,12 --preset fast
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from maya_dual_config import LOCAL_DIR, ROOT, load_maya_config

FRONT_LOG = LOCAL_DIR / "maya-dual-front.log"
PART_LOG = LOCAL_DIR / "maya-dual-part.log"


def _post_chat(port: int, model: str, prompt: str, max_tokens: int = 160) -> tuple[float, dict]:
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=180) as r:
        data = json.loads(r.read().decode("utf-8"))
    return time.time() - t0, data


def _parse_front_metrics(text: str) -> dict:
    turns = []
    cur = {}
    prev_own = prev_send = prev_wait = 0
    vram_free = ""
    for l in text.splitlines():
        m_v = re.search(r"in VRAM\), caches .*, (\d+ MiB) free", l)
        if m_v:
            vram_free = m_v.group(1)
        m_g = re.search(r"(\d+) generated in (\d+) ms \(([\d.]+) tok/s\)", l)
        if m_g:
            cur = {"gen": int(m_g.group(1)), "tps": float(m_g.group(3))}
        m_p = re.search(r"own layers \(verify\) (\d+) ms, sending (\d+) ms, waiting for answers (\d+) ms", l)
        if m_p and cur:
            own, send, wait = int(m_p.group(1)), int(m_p.group(2)), int(m_p.group(3))
            d_own, d_send, d_wait = own - prev_own, send - prev_send, wait - prev_wait
            tot = max(d_own + d_send + d_wait, 1)
            turns.append({
                **cur,
                "host_pct": round(100.0 * d_wait / tot, 1),
                "peer_pct": round(100.0 * d_own / tot, 1),
                "net_pct": round(100.0 * d_send / tot, 2),
            })
            prev_own, prev_send, prev_wait = own, send, wait
            cur = {}
    return {"peer_vram_free": vram_free, "turns": turns}


def _parse_part_vram(text: str) -> str:
    for l in text.splitlines():
        m = re.search(r"in VRAM\), caches .*, (\d+ MiB) free", l)
        if m:
            return m.group(1)
    return ""


def bench_cut(cfg_path: Path, model: str, port: int, cut: int, preset: str, max_tokens: int) -> dict:
    print(f"\n=== Testing cut {cut}:{40 - cut} (preset={preset}) ===", flush=True)
    cmd = [
        sys.executable, "-u", str(ROOT / "serve-maya-dual.py"),
        "--config", str(cfg_path),
        "--preset", preset,
        "--front-layers", str(cut),
        "--no-lan-bridge",
    ]
    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    res: dict = {"cut": cut, "split": f"{cut}:{40 - cut}", "preset": preset}
    try:
        t0 = time.time()
        while time.time() - t0 < 180:
            if proc.poll() is not None:
                raise RuntimeError(f"Launcher exited early rc={proc.returncode}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(2.0)
        else:
            raise RuntimeError("Timeout waiting for cluster ready")

        _post_chat(port, model, "Explain in 4 concise bullet points how TCP congestion control works.", max_tokens)
        _post_chat(port, model, "Write a short Python function to merge two sorted lists and explain its time complexity in 3 sentences.", max_tokens)
    finally:
        subprocess.run([sys.executable, "-u", str(ROOT / "serve-maya-dual.py"), "--config", str(cfg_path), "--stop"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        time.sleep(2.0)

    if FRONT_LOG.exists():
        res.update(_parse_front_metrics(FRONT_LOG.read_text(encoding="utf-8", errors="replace")))
    if PART_LOG.exists():
        res["host_vram_free"] = _parse_part_vram(PART_LOG.read_text(encoding="utf-8", errors="replace"))
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description="Auto layer-cut sweep for Project Maya Dual-PC")
    ap.add_argument("--config", help="Path to maya-dual.json (default: .local/maya-dual.json)")
    ap.add_argument("--cuts", default="10,11,12", help="Comma-separated peer front layer counts (default: 10,11,12)")
    ap.add_argument("--preset", default="fast", choices=["fast", "balanced", "full"], help="Preset to test (default: fast)")
    ap.add_argument("--max-tokens", type=int, default=160, help="Tokens per turn (default: 160)")
    ap.add_argument("--out", help="Optional JSON output path")
    args = ap.parse_args()

    cfg, cfg_path = load_maya_config(args.config)
    port = int(cfg["host"].get("http_port", 8080))
    model = str(cfg.get("model_name", "deepseek-v4.1-flash"))
    cuts = [int(x.strip()) for x in args.cuts.split(",") if x.strip()]

    results = [bench_cut(cfg_path, model, port, c, args.preset, args.max_tokens) for c in cuts]

    print("\n=== Maya Dual-PC Cut Sweep Summary ===")
    print(f"{'Split':8s} | {'T1 Cold':10s} | {'T2 Warm':10s} | {'Host %':8s} | {'Peer %':8s} | {'Host VRAM':10s} | {'Peer VRAM':10s}")
    best = None
    for r in results:
        ts = r.get("turns") or []
        t1 = ts[0]["tps"] if len(ts) >= 1 else 0.0
        t2 = ts[1]["tps"] if len(ts) >= 2 else 0.0
        hp = ts[-1]["host_pct"] if ts else 0.0
        pp = ts[-1]["peer_pct"] if ts else 0.0
        print(f"{r['split']:8s} | {t1:7.2f} t/s | {t2:7.2f} t/s | {hp:6.1f}%  | {pp:6.1f}%  | {r.get('host_vram_free','?'):10s} | {r.get('peer_vram_free','?'):10s}")
        if best is None or t2 > best[0]:
            best = (t2, r["split"])
    if best:
        print(f"Recommended cut (highest warm decode): {best[1]} ({best[0]:.2f} tok/s)")
    if args.out:
        Path(args.out).write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
