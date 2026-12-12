"""High-speed direct-Ethernet TCP pack & shard sync from primary host to peer host.

Reads `.local/maya-dual.json`, streams model GGUF shards (resolving any local junction/symlink
like `e_drive/`) and `maya-ds4/` pack metadata over the direct link (e.g. 5GbE TCP 55009),
strips `e_drive/` prefixes in peer `tensors.txt` for single-drive peer layouts, and verifies
`--pack-info` on the peer.

Usage:
  python maya-sync.py --skip-engram
  python maya-sync.py --config .local/maya-dual.json
"""
from __future__ import annotations

import argparse
import base64
import posixpath
import socket
import struct
import subprocess
import time
from pathlib import Path

from maya_dual_config import LOCAL_DIR, load_maya_config, peer_is_linux, peer_path, ssh_base_cmd

REMOTE_RECV = r'''
import os, socket, struct, sys
from pathlib import Path

bind_ip, port_s, root_s = sys.argv[1], sys.argv[2], sys.argv[3]
port = int(port_s)
root = Path(root_s)
root.mkdir(parents=True, exist_ok=True)

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
srv.bind((bind_ip, port))
srv.listen(1)
print("RECV_READY", flush=True)
conn, _ = srv.accept()
conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)

def recv_exact(n):
    buf = bytearray(n)
    mv = memoryview(buf)
    got = 0
    while got < n:
        k = conn.recv_into(mv[got:], n - got)
        if k == 0:
            raise EOFError("Connection closed early")
        got += k
    return bytes(buf)

while True:
    hdr = recv_exact(12)
    name_len, size = struct.unpack("!IQ", hdr)
    if name_len == 0:
        break
    rel = recv_exact(name_len).decode("utf-8")
    dst = root / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    rem = size
    buf = bytearray(8 * 1024 * 1024)
    mv = memoryview(buf)
    with dst.open("wb") as f:
        while rem > 0:
            want = min(len(buf), rem)
            k = conn.recv_into(mv[:want], want)
            if k == 0:
                raise EOFError(f"EOF while receiving {rel}")
            f.write(mv[:k])
            rem -= k
    conn.sendall(b"OK")
    print(f"RECV_OK {rel} {size}", flush=True)

conn.close()
srv.close()
print("RECV_DONE", flush=True)
'''


def main() -> int:
    ap = argparse.ArgumentParser(description="Direct-Ethernet high-speed Maya pack sync to peer host")
    ap.add_argument("--config", help="Path to maya-dual.json (default: .local/maya-dual.json)")
    ap.add_argument("--skip-engram", action="store_true", help="Skip transferring large >100GB Engram shard (reuse existing on peer)")
    ap.add_argument("--pack-only", action="store_true", help="Sync only maya-ds4/ pack metadata without GGUF shards")
    args = ap.parse_args()

    cfg, _ = load_maya_config(args.config)
    host = cfg["host"]
    peer = cfg["peer"]

    is_linux = peer_is_linux(cfg)
    host_pack = Path(host["pack_dir"])
    host_model_root = host_pack.parent
    peer_pack = peer_path(str(peer.get("pack_dir") or host["pack_dir"]), is_linux)
    peer_model_root = posixpath.dirname(peer_pack.rstrip("/")) if is_linux else str(Path(peer_pack).parent).replace("/", "\\")
    port = int(peer.get("sync_port", 55009))
    peer_ip = str(peer["link_ip"])
    remote_py = peer_path(str(peer["python_exe"]), is_linux)

    tensors_path = host_pack / "tensors.txt"
    if not tensors_path.is_file():
        raise FileNotFoundError(f"Missing {tensors_path}")

    items: list[tuple[Path, str]] = []
    if not args.pack_only:
        for line in tensors_path.read_text(encoding="utf-8").splitlines():
            if not line.startswith("file "):
                continue
            parts = line.split(None, 2)
            if len(parts) < 3:
                continue
            rel_entry = parts[2].strip()
            if rel_entry.startswith("../"):
                continue  # external drafter (e.g. ../dspark/dspark-xs2.bin)
            src = (host_model_root / rel_entry).resolve()
            if not src.is_file():
                raise FileNotFoundError(f"Missing shard referenced by tensors.txt: {src}")
            if args.skip_engram and src.stat().st_size > 100_000_000_000:
                print(f"[SKIP ENGRAM] {src.name} ({src.stat().st_size/1e9:.1f} GB)", flush=True)
                continue
            items.append((src, src.name))

    # Strip e_drive/ prefix in peer tensors.txt (and normalize LF + model_dir in ds4.txt for Linux peers)
    tmp_tensors = LOCAL_DIR / "tensors_peer_sync.txt"
    tmp_ds4 = LOCAL_DIR / "ds4_peer_sync.txt"
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    tensors_txt = tensors_path.read_text(encoding="utf-8").replace("e_drive/", "")
    if is_linux:
        tensors_txt = tensors_txt.replace("\r\n", "\n")
    tmp_tensors.write_text(tensors_txt, encoding="utf-8", newline="\n" if is_linux else None)

    ds4_path = host_pack / "ds4.txt"
    if ds4_path.is_file():
        lines = []
        for ln in ds4_path.read_text(encoding="utf-8").splitlines():
            if ln.startswith("model_dir "):
                lines.append(f"model_dir {peer_model_root}")
            else:
                lines.append(ln)
        tmp_ds4.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n" if is_linux else None)

    for p in sorted(host_pack.rglob("*")):
        if not p.is_file():
            continue
        if p.name in ("lane-times.txt", "vram-late.txt") or "dense-req-" in p.as_posix():
            continue
        rel = "maya-ds4/" + p.relative_to(host_pack).as_posix()
        if p.name == "tensors.txt":
            items.append((tmp_tensors, rel))
        elif p.name == "ds4.txt" and tmp_ds4.is_file():
            items.append((tmp_ds4, rel))
        else:
            items.append((p, rel))

    b64 = base64.b64encode(REMOTE_RECV.encode("utf-8")).decode("ascii")
    recv_proc = subprocess.Popen(
        ssh_base_cmd(cfg, connect_timeout=10) + [
            f'"{remote_py}" -u -c "import base64; exec(base64.b64decode(\'{b64}\').decode())" {peer_ip} {port} "{peer_model_root}"'
        ],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
    )
    assert recv_proc.stdout is not None
    line = recv_proc.stdout.readline().strip()
    if line != "RECV_READY":
        raise RuntimeError(f"Peer receiver failed: {line}\n{recv_proc.stdout.read()}")

    t_all = time.time()
    total_bytes = 0
    sock = socket.create_connection((peer_ip, port), timeout=60)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 * 1024 * 1024)
    try:
        buf = bytearray(8 * 1024 * 1024)
        mv = memoryview(buf)
        for src, rel in items:
            sz = src.stat().st_size
            rel_b = rel.encode("utf-8")
            sock.sendall(struct.pack("!IQ", len(rel_b), sz) + rel_b)
            t0 = time.time()
            with src.open("rb") as f:
                while True:
                    n = f.readinto(buf)
                    if not n:
                        break
                    sock.sendall(mv[:n])
            if sock.recv(2) != b"OK":
                raise RuntimeError(f"Bad ACK for {rel}")
            total_bytes += sz
            if sz > 10_000_000:
                dt = max(time.time() - t0, 0.001)
                print(f"[SENT] {rel} ({sz/1e9:.2f} GB) in {dt:.1f}s ({sz/dt/1e6:.1f} MB/s)", flush=True)
        sock.sendall(struct.pack("!IQ", 0, 0))
    finally:
        sock.close()

    recv_proc.wait(timeout=30)
    dt_all = max(time.time() - t_all, 0.001)
    print(f"[SYNC DONE] {total_bytes/1e9:.2f} GB in {dt_all:.1f}s ({total_bytes/dt_all/1e6:.1f} MB/s)", flush=True)

    # Verify --pack-info on peer
    out = subprocess.check_output(
        ssh_base_cmd(cfg, connect_timeout=10) + [f'"{peer_path(peer["exe"], is_linux)}" --pack "{peer_pack}" --pack-info'],
        text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    for l in out.splitlines():
        if any(k in l for k in ("pack-info:", "Engram:", "drafter:", "files:", "trunk's")):
            print("[PEER]", l, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
