"""Read-only LAN Dual-PC Live Monitor & /metrics adapter for decoupled llama.cpp (Host Main + Peer RPC Vision)."""
from __future__ import annotations

import argparse
import collections
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import urllib.request


class MemoryStatus(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
        (k, ctypes.c_uint64)
        for k in ("total", "available", "page_total", "page_available", "virtual_total", "virtual_available", "virtual_extended")
    ]


def sample_ram_local() -> dict:
    if os.name == "nt":
        mem = MemoryStatus()
        mem.length = ctypes.sizeof(mem)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            return {
                "ram_total": mem.total,
                "ram_used": mem.total - mem.available,
                "ram_load_pct": mem.load,
            }
        return {}
    try:
        info = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            k, _, rest = line.partition(":")
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                info[k] = int(parts[0]) * 1024
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        if total:
            used = max(0, total - avail)
            return {"ram_total": total, "ram_used": used, "ram_load_pct": round(100.0 * used / total, 1)}
    except OSError:
        pass
    return {}


def sample_gpu_local() -> dict:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi", "-i", "0",
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=2,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        parts = [p.strip() for p in out.split(",")]
        return {
            "gpu_name": parts[0],
            "gpu_util": float(parts[1]),
            "gpu_mem_used": int(float(parts[2]) * 1024 * 1024),
            "gpu_mem_total": int(float(parts[3]) * 1024 * 1024),
            "gpu_temp": float(parts[4]),
            "gpu_power": float(parts[5]) if len(parts) > 5 and parts[5] not in ("N/A", "[N/A]") else 0.0,
        }
    except Exception:
        return {}


def sample_peer_linux(peer_ip: str, peer_user: str, ssh_key: str) -> dict:
    remote_cmd = (
        "nvidia-smi -i 0 --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw "
        "--format=csv,noheader,nounits; "
        "free -b | awk '/^Mem:/{print $2,$3}'; "
        "pgrep -x ggml-rpc-server >/dev/null && echo RPC_UP || echo RPC_DOWN"
    )
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2"]
    if ssh_key:
        cmd.extend(["-i", ssh_key])
    cmd.extend([f"{peer_user}@{peer_ip}", remote_cmd])
    try:
        out = subprocess.check_output(
            cmd,
            text=True,
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip().splitlines()
        if len(out) < 3:
            return {"online": False, "host": peer_ip, "rpc": "UNKNOWN"}
        gparts = [p.strip() for p in out[0].split(",")]
        mparts = out[1].split()
        ram_total = int(mparts[0]) if len(mparts) >= 2 else 0
        ram_used = int(mparts[1]) if len(mparts) >= 2 else 0
        return {
            "online": True,
            "host": peer_ip,
            "rpc": out[2].strip(),
            "gpu_name": gparts[0],
            "gpu_util": float(gparts[1]),
            "gpu_mem_used": int(float(gparts[2]) * 1024 * 1024),
            "gpu_mem_total": int(float(gparts[3]) * 1024 * 1024),
            "gpu_temp": float(gparts[4]),
            "gpu_power": float(gparts[5]) if len(gparts) > 5 and gparts[5] not in ("N/A", "[N/A]") else 0.0,
            "ram_total": ram_total,
            "ram_used": ram_used,
            "ram_load_pct": round(100.0 * ram_used / ram_total, 1) if ram_total else 0.0,
        }
    except Exception as e:
        return {"online": False, "host": peer_ip, "rpc": "OFFLINE", "error": str(e)[:100]}


def get_json(url: str, timeout: float = 2.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


class State:
    def __init__(self, upstream: str, host_name: str, peer_name: str, peer_ip: str, peer_user: str, ssh_key: str):
        self.upstream = upstream.rstrip("/")
        self.host_name = host_name
        self.peer_name = peer_name
        self.peer_ip = peer_ip
        self.peer_user = peer_user
        self.ssh_key = ssh_key
        self.lock = threading.Lock()
        self.peer_lock = threading.Lock()
        self.peer = {"online": False, "host": peer_ip, "rpc": "DISABLED" if not peer_ip else "CHECKING"}
        self.last_task = None
        self.last_dec = None
        self.last_dec_t = None
        self.last_pp = None
        self.last_pp_t = None
        self.tg_rate = 0.0
        self.pp_rate = 0.0
        self.history = collections.deque(maxlen=60)
        self.latest = {}

    def poll_peer_once(self) -> None:
        if not self.peer_ip:
            return
        p = sample_peer_linux(self.peer_ip, self.peer_user, self.ssh_key)
        with self.peer_lock:
            self.peer = p

    def poll_once(self) -> None:
        now = time.time()
        hw = {}
        hw.update(sample_gpu_local())
        hw.update(sample_ram_local())

        props = {}
        slots = []
        healthy = False
        err = None
        try:
            h = get_json(f"{self.upstream}/health", 1.5)
            healthy = h.get("status") == "ok"
            props = get_json(f"{self.upstream}/props", 1.5)
            slots = get_json(f"{self.upstream}/slots", 1.5)
        except Exception as e:
            err = str(e)

        s0 = slots[0] if isinstance(slots, list) and slots else {}
        is_proc = bool(s0.get("is_processing"))
        id_task = s0.get("id_task")
        n_ctx = int(s0.get("n_ctx") or props.get("default_generation_settings", {}).get("n_ctx") or 0)
        n_prompt = int(s0.get("n_prompt_tokens") or 0)
        n_pp_proc = int(s0.get("n_prompt_tokens_processed") or 0)
        n_cache = int(s0.get("n_prompt_tokens_cache") or 0)
        nt = (s0.get("next_token") or [{}])[0] if isinstance(s0.get("next_token"), list) else {}
        n_dec = int(nt.get("n_decoded") or 0)
        n_rem = int(nt.get("n_remain") or 0)
        max_tok = int((s0.get("params") or {}).get("max_tokens") or (s0.get("params") or {}).get("n_predict") or 0)

        if id_task != self.last_task:
            self.last_task = id_task
            self.last_dec = n_dec
            self.last_dec_t = now
            self.last_pp = n_pp_proc
            self.last_pp_t = now
            self.tg_rate = 0.0
            self.pp_rate = 0.0
        else:
            if is_proc and self.last_dec is not None and self.last_dec_t is not None and now > self.last_dec_t:
                dt = now - self.last_dec_t
                dd = n_dec - self.last_dec
                if dd > 0:
                    inst = dd / dt
                    self.tg_rate = round(inst if self.tg_rate == 0 else (0.55 * inst + 0.45 * self.tg_rate), 2)
                    self.last_dec = n_dec
                    self.last_dec_t = now
                elif dt > 3.0:
                    self.tg_rate = 0.0
            if is_proc and self.last_pp is not None and self.last_pp_t is not None and now > self.last_pp_t:
                dt = now - self.last_pp_t
                dp = n_pp_proc - self.last_pp
                if dp > 0:
                    self.pp_rate = round(dp / dt, 1)
                    self.last_pp = n_pp_proc
                    self.last_pp_t = now
            if not is_proc:
                self.tg_rate = 0.0

        phase = "idle"
        state = "idle"
        if not healthy:
            phase = "offline"
            state = "offline"
        elif is_proc:
            if n_dec > 0:
                state = "generating"
                phase = "decode"
            else:
                state = "prefilling"
                phase = "prefill"

        model_name = props.get("model_alias") or "llama-server"
        vision_on = bool((props.get("modalities") or {}).get("vision"))
        with self.peer_lock:
            peer_copy = dict(self.peer)

        topo = (
            f"{self.host_name} CUDA0 (Main) + {self.peer_name} RPC0 (Vision)"
            if vision_on and peer_copy.get("rpc") == "RPC_UP"
            else f"{self.host_name} CUDA0"
        )
        snap = {
            "time": now,
            "ok": healthy,
            "error": err,
            "upstream": self.upstream,
            "host_name": self.host_name,
            "peer_name": self.peer_name,
            "engine": {
                "backend": "llama.cpp",
                "model": model_name,
                "max_context": n_ctx,
                "slots": props.get("total_slots", 1),
                "vision": vision_on,
                "topology": topo,
            },
            "live": {
                "state": state,
                "phase": phase,
                "queued": 0,
                "tok_s": self.tg_rate,
                "prefill_tok_s_mean": self.pp_rate,
                "prompt_total": n_prompt,
                "prompt_read": n_pp_proc,
                "prompt_cache": n_cache,
                "generated": n_dec,
                "remain": n_rem,
                "max_tokens": max_tok,
                "task_id": id_task,
            },
            "hardware": hw,
            "peer": peer_copy,
            "peer_3060": peer_copy,
            "requests": [
                {
                    "decode_tok_s": self.tg_rate,
                    "prompt_tokens": n_prompt,
                    "output_tokens": n_dec,
                }
            ],
        }
        with self.lock:
            self.history.append({
                "t": round(now, 1),
                "tg": self.tg_rate,
                "gpu_host": hw.get("gpu_util", 0),
                "gpu_peer": peer_copy.get("gpu_util", 0),
            })
            snap["history"] = list(self.history)
            self.latest = snap


HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Strata-Tunnel Dual-PC llama.cpp Monitor</title>
<style>
  :root { --bg:#0d1117; --card:#161b22; --bd:#30363d; --fg:#e6edf3; --muted:#8b949e; --acc:#58a6ff; --ok:#3fb950; --warn:#d29922; --purp:#a371f7; }
  * { box-sizing:border-box; font-family:system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }
  body { margin:0; padding:18px; background:var(--bg); color:var(--fg); }
  .top { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:16px; }
  h1 { margin:0; font-size:20px; }
  .badges { display:flex; gap:8px; flex-wrap:wrap; }
  .badge { padding:4px 10px; border-radius:999px; font-size:12px; font-weight:600; background:#21262d; border:1px solid var(--bd); }
  .badge.gen { background:#122d1e; color:var(--ok); border-color:#238636; }
  .badge.pre { background:#2d2208; color:var(--warn); border-color:#9e6a03; }
  .badge.vis { background:#231838; color:var(--purp); border-color:#6e40c9; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:14px; }
  .card { background:var(--card); border:1px solid var(--bd); border-radius:10px; padding:14px 16px; }
  .lbl { font-size:12px; color:var(--muted); margin-bottom:6px; display:flex; justify-content:space-between; }
  .val { font-size:26px; font-weight:700; letter-spacing:-0.5px; }
  .sub { font-size:12px; color:var(--muted); margin-top:6px; }
  .bar { height:8px; background:#21262d; border-radius:4px; overflow:hidden; margin-top:8px; }
  .fill { height:100%; background:var(--acc); transition:width .3s; }
  .fill.ok { background:var(--ok); }
  .fill.purp { background:var(--purp); }
  a { color:var(--acc); text-decoration:none; }
  canvas { width:100%; height:84px; display:block; margin-top:8px; }
</style>
</head>
<body>
  <div class="top">
    <div>
      <h1 id="model">Strata-Tunnel Dual-PC Monitor</h1>
      <div class="sub"><span id="topo">Decoupled Dual-PC</span> · <a id="webui" href="/" target="_blank">WebUI (:8080)</a> · <a href="/metrics" target="_blank">/metrics JSON</a></div>
    </div>
    <div class="badges">
      <span id="visbadge" class="badge">Vision: --</span>
      <span id="rpcbadge" class="badge">Peer RPC: --</span>
      <span id="state" class="badge">Connecting...</span>
    </div>
  </div>
  <div class="grid">
    <div class="card">
      <div class="lbl"><span>Decode Speed</span><span>Task #<span id="task">-</span></span></div>
      <div class="val"><span id="tg">--</span> <span style="font-size:15px;font-weight:400">tok/s</span></div>
      <div class="sub">Prefill: <span id="pp">--</span> tok/s</div>
      <canvas id="spark" width="320" height="84"></canvas>
    </div>
    <div class="card">
      <div class="lbl"><span>Context & Output</span><span>Max <span id="ctx">0</span></span></div>
      <div class="val"><span id="gen">0</span> <span style="font-size:15px;font-weight:400">/ <span id="maxout">0</span></span></div>
      <div class="bar"><div id="genbar" class="fill ok" style="width:0%"></div></div>
      <div class="sub">Prompt: <span id="ptot">0</span> (KV Cache Hit <span id="pcache">0</span>)</div>
    </div>
    <div class="card">
      <div class="lbl"><span id="gname">Primary GPU (Main Model)</span><span>CUDA0</span></div>
      <div class="val"><span id="vram">--</span> <span style="font-size:15px;font-weight:400">GiB</span></div>
      <div class="bar"><div id="vrambar" class="fill" style="width:0%"></div></div>
      <div class="sub">GPU <span id="gutil">--</span>% · <span id="gtemp">--</span>°C · <span id="gpow">--</span>W</div>
      <div class="sub">Host RAM (MoE Pool): <span id="ram">--</span> GiB (<span id="rampct">--</span>%)</div>
      <div class="bar"><div id="rambar" class="fill" style="width:0%"></div></div>
    </div>
    <div class="card">
      <div class="lbl"><span id="p3name">Peer GPU (Vision mmproj)</span><span id="p3ip">RPC0</span></div>
      <div class="val"><span id="p3vram">--</span> <span style="font-size:15px;font-weight:400">GiB</span></div>
      <div class="bar"><div id="p3vrambar" class="fill purp" style="width:0%"></div></div>
      <div class="sub">GPU <span id="p3util">--</span>% · <span id="p3temp">--</span>°C · <span id="p3pow">--</span>W</div>
      <div class="sub">Peer RAM: <span id="p3ram">--</span> GiB (<span id="p3rampct">--</span>%)</div>
      <div class="bar"><div id="p3rambar" class="fill purp" style="width:0%"></div></div>
    </div>
  </div>
<script>
const $ = id => document.getElementById(id);
const gib = b => b ? (b / 1073741824).toFixed(2) : '--';
$('webui').href = `${location.protocol}//${location.hostname}:8080/`;
function drawSpark(hist) {
  const c = $('spark'), ctx = c.getContext('2d');
  ctx.clearRect(0, 0, c.width, c.height);
  if (!hist || hist.length < 2) return;
  const maxV = Math.max(50, ...hist.map(h => h.tg || 0));
  ctx.strokeStyle = '#3fb950'; ctx.lineWidth = 2; ctx.beginPath();
  hist.forEach((h, i) => {
    const x = (i / (hist.length - 1)) * c.width;
    const y = c.height - 6 - ((h.tg || 0) / maxV) * (c.height - 14);
    i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
  });
  ctx.stroke();
}
async function tick() {
  try {
    const d = await (await fetch('/metrics', {cache:'no-store'})).json();
    $('model').textContent = d.engine.model;
    $('topo').textContent = d.engine.topology || 'llama.cpp';
    const st = $('state');
    st.textContent = `${d.live.state.toUpperCase()} · ${d.live.phase}`;
    st.className = 'badge ' + (d.live.state === 'generating' ? 'gen' : d.live.state === 'prefilling' ? 'pre' : '');
    const vb = $('visbadge');
    vb.textContent = d.engine.vision ? 'Vision: ON' : 'Vision: OFF';
    vb.className = 'badge ' + (d.engine.vision ? 'vis' : '');
    const p3 = d.peer || {};
    const rb = $('rpcbadge');
    rb.textContent = `Peer RPC: ${p3.rpc || 'OFFLINE'}`;
    rb.className = 'badge ' + (p3.rpc === 'RPC_UP' ? 'gen' : '');

    $('tg').textContent = (d.live.tok_s || 0).toFixed(1);
    $('pp').textContent = (d.live.prefill_tok_s_mean || 0).toFixed(1);
    $('task').textContent = d.live.task_id ?? '-';
    $('gen').textContent = d.live.generated;
    $('maxout').textContent = d.live.max_tokens;
    $('genbar').style.width = d.live.max_tokens ? Math.min(100, 100 * d.live.generated / d.live.max_tokens) + '%' : '0%';
    $('ptot').textContent = d.live.prompt_total;
    $('pcache').textContent = d.live.prompt_cache;
    $('ctx').textContent = d.engine.max_context;

    const h = d.hardware || {};
    if (h.gpu_name) $('gname').textContent = `${d.host_name || 'Host'} · ${h.gpu_name}`;
    $('vram').textContent = `${gib(h.gpu_mem_used)} / ${gib(h.gpu_mem_total)}`;
    $('vrambar').style.width = h.gpu_mem_total ? (100 * h.gpu_mem_used / h.gpu_mem_total).toFixed(1) + '%' : '0%';
    $('gutil').textContent = h.gpu_util ?? '--';
    $('gtemp').textContent = h.gpu_temp ?? '--';
    $('gpow').textContent = h.gpu_power ? h.gpu_power.toFixed(0) : '--';
    $('ram').textContent = `${gib(h.ram_used)} / ${gib(h.ram_total)}`;
    $('rambar').style.width = h.ram_total ? (100 * h.ram_used / h.ram_total).toFixed(1) + '%' : '0%';
    $('rampct').textContent = h.ram_load_pct ?? '--';

    if (p3.host) $('p3ip').textContent = `RPC0 ${p3.host}`;
    if (p3.online) {
      if (p3.gpu_name) $('p3name').textContent = `${d.peer_name || 'Peer'} · ${p3.gpu_name}`;
      $('p3vram').textContent = `${gib(p3.gpu_mem_used)} / ${gib(p3.gpu_mem_total)}`;
      $('p3vrambar').style.width = p3.gpu_mem_total ? (100 * p3.gpu_mem_used / p3.gpu_mem_total).toFixed(1) + '%' : '0%';
      $('p3util').textContent = p3.gpu_util ?? '--';
      $('p3temp').textContent = p3.gpu_temp ?? '--';
      $('p3pow').textContent = p3.gpu_power ? p3.gpu_power.toFixed(0) : '--';
      $('p3ram').textContent = `${gib(p3.ram_used)} / ${gib(p3.ram_total)}`;
      $('p3rambar').style.width = p3.ram_total ? (100 * p3.ram_used / p3.ram_total).toFixed(1) + '%' : '0%';
      $('p3rampct').textContent = p3.ram_load_pct ?? '--';
    } else {
      $('p3vram').textContent = p3.rpc || 'OFFLINE';
      $('p3vrambar').style.width = '0%';
      $('p3ram').textContent = '--';
    }
    drawSpark(d.history);
  } catch (e) {
    $('state').textContent = 'OFFLINE';
    $('state').className = 'badge';
  }
}
tick();
setInterval(tick, 1000);
</script>
</body>
</html>
"""


def main() -> None:
    ap = argparse.ArgumentParser(description="Strata-Tunnel Dual-PC llama.cpp live monitor")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--upstream", default="http://127.0.0.1:8080")
    ap.add_argument("--host-name", default="primary")
    ap.add_argument("--peer-name", default="peer")
    ap.add_argument("--peer-ip", default="")
    ap.add_argument("--peer-user", default="vic")
    ap.add_argument("--ssh-key", default="")
    ap.add_argument("--allow-cidr", action="append", default=[])
    args = ap.parse_args()

    cidrs = args.allow_cidr or ["127.0.0.0/8", "192.168.0.0/24"]
    allowed_nets = [IPv4Network(c, strict=False) for c in cidrs]

    state = State(args.upstream, args.host_name, args.peer_name, args.peer_ip, args.peer_user, args.ssh_key)
    state.poll_peer_once()
    state.poll_once()

    threading.Thread(target=lambda: (None, [time.sleep(1.0) or state.poll_once() for _ in iter(int, 1)]), daemon=True).start()
    if args.peer_ip:
        threading.Thread(target=lambda: (None, [time.sleep(2.0) or state.poll_peer_once() for _ in iter(int, 1)]), daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def _allowed(self) -> bool:
            try:
                ip = IPv4Address(self.client_address[0].replace("::ffff:", ""))
                return any(ip in net for net in allowed_nets)
            except Exception:
                return False

        def do_GET(self):
            if not self._allowed():
                self.send_error(403, "Forbidden")
                return
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path in ("/metrics", "/api/status"):
                with state.lock:
                    body = json.dumps(state.latest, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404, "Not Found")

        def log_message(self, fmt, *args):
            pass

    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"Strata-Tunnel Dual-PC Monitor listening on http://{args.bind}:{args.port}/ (upstream {args.upstream}, peer {args.peer_ip or 'none'})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
