#!/usr/bin/env python3
"""Download the pinned engine and weights of one catalog choice, verify SHA-256, unpack into new folders.

  stage.py CHOICE_ID [--dest ~/strata-deploy] [--vision] [--engine-only | --weights-only] [--dry-run]

It never starts, stops or overwrites anything.
"""
import argparse
import hashlib
import json
import os
import pathlib
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent


def sha256_of(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def download(url: str, dest: pathlib.Path, sha256: str) -> str:
    if dest.exists():
        if sha256_of(dest) == sha256:
            return "already verified"
        raise RuntimeError(f"{dest} exists with a different SHA-256; move it away first")
    if not url.startswith("https://"):
        raise RuntimeError(f"refusing non-HTTPS URL: {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    request = urllib.request.Request(url, headers={"User-Agent": "Strata-Tunnel"})
    if have:
        request.add_header("Range", f"bytes={have}-")
    try:
        response = urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as error:
        if not (have and error.code == 416):   # 416: the .part file is already complete
            raise
        response = None
    if response is not None:
        with response, part.open("ab" if response.status == 206 else "wb") as handle:
            shown = time.monotonic()
            while block := response.read(1 << 20):
                handle.write(block)
                if time.monotonic() - shown > 30:
                    print(f"  {dest.name}: {handle.tell() / 1e9:.1f} GB", file=sys.stderr, flush=True)
                    shown = time.monotonic()
    got = sha256_of(part)
    if got != sha256:
        part.unlink()
        raise RuntimeError(f"SHA-256 mismatch for {dest.name}: expected {sha256}, got {got}")
    part.replace(dest)
    return "downloaded"


def unpack(archive: pathlib.Path, target: pathlib.Path) -> str:
    if target.exists():
        return "already unpacked"
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("unpacking needs Python 3.10.12+ or 3.11.4+ (tarfile data filter)")
    work = pathlib.Path(tempfile.mkdtemp(prefix=target.name + ".", dir=target.parent))
    with tarfile.open(archive) as handle:
        handle.extractall(work, filter="data")
    entries = list(work.iterdir())
    (entries[0] if len(entries) == 1 and entries[0].is_dir() else work).rename(target)
    if work.exists():
        work.rmdir()
    return "unpacked"


def items_for(catalog: dict, choice: dict, dest: pathlib.Path, vision: bool) -> list[dict]:
    engine = catalog["engines"][choice["engine"]]
    items = []
    for asset in [engine[key] for key in ("asset", "signature") if key in engine]:
        url, name = asset["url"], asset["url"].rsplit("/", 1)[1]
        folder = f"{choice['engine']}-{engine['version']}"
        packed = name.endswith(".tar.gz")
        items.append({"kind": "engine", "url": url, "sha256": asset["sha256"], "size": 0,
                      "file": dest / ("downloads" if packed else folder) / name,
                      "unpack_to": dest / folder if packed else None})
    mirror = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
    for weight in choice["weights"] + (choice.get("vision_weights", []) if vision else []):
        items.append({"kind": "weights", "sha256": weight["sha256"], "size": weight["size"],
                      "url": f"{mirror}/{weight['repo']}/resolve/{weight['revision']}/{urllib.parse.quote(weight['path'])}",
                      "file": dest / "models" / weight["repo"].split("/")[1] / weight["path"], "unpack_to": None})
    return items


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("choice", help="a catalog choice id, as printed by plan.py")
    parser.add_argument("--dest", default="~/strata-deploy")
    parser.add_argument("--vision", action="store_true", help="also fetch the vision projector, if listed")
    only = parser.add_mutually_exclusive_group()
    only.add_argument("--engine-only", action="store_true")
    only.add_argument("--weights-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="print the list, download nothing")
    args = parser.parse_args()

    catalog = json.loads((ROOT / "catalog" / "catalog.json").read_text(encoding="utf-8"))
    choice = next((c for c in catalog["choices"] if c["id"] == args.choice), None)
    if choice is None:
        sys.exit("unknown choice; one of: " + ", ".join(c["id"] for c in catalog["choices"]))
    dest = pathlib.Path(args.dest).expanduser().resolve()
    items = items_for(catalog, choice, dest, args.vision)
    if args.engine_only:
        items = [i for i in items if i["kind"] == "engine"]
    if args.weights_only:
        items = [i for i in items if i["kind"] == "weights"]
    engine = catalog["engines"][choice["engine"]]
    if not choice["weights"] or "asset" not in engine:
        print(f"note: what is not listed here is fetched or built by the scripts of {engine['recipe']}", file=sys.stderr)
    if args.dry_run:
        for item in items:
            print(f"{item['kind']}: {item['url']} -> {item['file']} ({item['size'] / 1e9:.1f} GB) sha256={item['sha256']}")
        return 0

    dest.mkdir(parents=True, exist_ok=True)
    missing = sum(i["size"] for i in items if not i["file"].exists())
    free = shutil.disk_usage(dest).free
    if missing > free:
        sys.exit(f"need {missing / 1e9:.0f} GB in {dest}, only {free / 1e9:.0f} GB free")
    for item in items:
        state = download(item["url"], item["file"], item["sha256"])
        if item["unpack_to"]:
            state += ", " + unpack(item["file"], item["unpack_to"])
        print(f"{item['kind']}: {item['unpack_to'] or item['file']} ({state})")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, tarfile.TarError) as error:
        sys.exit(f"ERROR: {error}")
