#!/usr/bin/env python3
"""Fetch or update independent companion repositories listed in ecosystem.json.

Companions (such as Cockpit or EarthDive MCP) live in separate repositories and are cloned
into .companions/ (gitignored) — never merged into Strata-Tunnel.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent
MANIFEST = ROOT / "ecosystem.json"


def load_manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def fetch_one(name: str, entry: dict, *, url_override: str | None = None, dir_override: str | None = None) -> int:
    url = (url_override or entry.get("repo_url") or "").strip()
    if not url:
        print(f"[companion] ERROR: no repo_url configured for '{name}'", file=sys.stderr)
        return 2
    dst_raw = dir_override or entry.get("default_dir") or f".companions/{name}"
    dst = pathlib.Path(dst_raw).expanduser()
    if not dst.is_absolute():
        dst = (ROOT / dst).resolve()

    if (dst / ".git").is_dir():
        print(f"[companion:{name}] Updating existing checkout in {dst} ...")
        res = subprocess.run(["git", "-C", str(dst), "pull", "--ff-only"], check=False)
        return res.returncode

    dst.parent.mkdir(parents=True, exist_ok=True)
    print(f"[companion:{name}] Cloning {url} -> {dst} ...")
    res = subprocess.run(["git", "clone", "--depth", "1", url, str(dst)], check=False)
    return res.returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Pull independent ecosystem repositories on demand")
    ap.add_argument("target", nargs="?", help="Companion name (e.g. cockpit, earthdive, or all)")
    ap.add_argument("--list", action="store_true", help="List available independent companion repositories")
    ap.add_argument("--url", default=None, help="Override git repository URL")
    ap.add_argument("--dir", default=None, help="Override target checkout directory")
    ap.add_argument("--json", action="store_true", help="Output list in JSON format")
    args = ap.parse_args(argv)

    manifest = load_manifest()
    companions: dict = manifest.get("companions") or {}

    if args.list or not args.target:
        if args.json:
            print(json.dumps(manifest, ensure_ascii=False, indent=2))
            return 0
        print("=== Strata-Tunnel Independent Ecosystem Companions ===")
        print(manifest.get("policy", ""))
        print()
        for key, item in companions.items():
            dst = (ROOT / item.get("default_dir", f".companions/{key}")).resolve()
            state = "INSTALLED" if (dst / ".git").is_dir() else "NOT INSTALLED"
            print(f"  - {key:12s} [{state}] {item.get('name')}")
            print(f"    repo : {item.get('repo_url')}")
            print(f"    role : {item.get('role')}")
        print("\nUsage: python fetch-companion.py <cockpit|earthdive|all> [--url <repo>] [--dir <path>]")
        return 0

    if args.target == "all":
        if args.url or args.dir:
            print("[companion] --url/--dir cannot be combined with 'all'", file=sys.stderr)
            return 2
        rc = 0
        for key, item in companions.items():
            rc |= fetch_one(key, item)
        return rc

    if args.target not in companions:
        print(f"[companion] Unknown companion '{args.target}'. Known: {', '.join(companions)}", file=sys.stderr)
        return 2
    return fetch_one(args.target, companions[args.target], url_override=args.url, dir_override=args.dir)


if __name__ == "__main__":
    raise SystemExit(main())
