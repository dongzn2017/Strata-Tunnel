#!/usr/bin/env python3
"""Lightweight dark Web workspace for Voice Cockpit (file tree + preview + live dual-GPU monitor)."""
from __future__ import annotations

import argparse
import asyncio
import datetime
import html
import json
import mimetypes
import os
import pathlib
import re
import subprocess
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".run", ".edge-profile", ".pytest_cache"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico"}
MD_EXTS = {".md", ".markdown"}
HTML_EXTS = {".html", ".htm"}
MAX_TEXT_BYTES = 2 * 1024 * 1024

OPENCODE_URL = os.environ.get("OPENCODE_URL", "http://127.0.0.1:4096").rstrip("/")
LLM_HEALTH_URL = os.environ.get("LLM_HEALTH_URL", "http://127.0.0.1:18080/health")

ROOT_DIR = pathlib.Path.cwd().resolve()
SUBSCRIBERS: set[asyncio.Queue[str]] = set()
VOICE_STATE: dict = {"state": "idle", "model": "—", "text": "", "detail": "按住 F9 说话", "time": ""}
STATUS_CACHE: dict = {"updated": "", "llm": None, "sessions": [], "voice": VOICE_STATE}
_POLLER_TASK: asyncio.Task | None = None


class SelectSessionBody(BaseModel):
    sessionID: str


class VoiceStatusBody(BaseModel):
    state: str
    model: str = ""
    text: str = ""
    detail: str = ""


def safe_resolve(rel_path: str) -> pathlib.Path:
    rel = rel_path.replace("\\", "/").lstrip("/")
    target = (ROOT_DIR / rel).resolve()
    try:
        target.relative_to(ROOT_DIR)
    except ValueError:
        raise HTTPException(status_code=403, detail="Path outside workspace root")
    return target


def build_tree(base: pathlib.Path, query: str = "") -> list[dict]:
    q = query.strip().lower()
    nodes: list[dict] = []
    try:
        entries = sorted(base.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError:
        return nodes
    for p in entries:
        if p.name in SKIP_DIRS:
            continue
        rel = p.relative_to(ROOT_DIR).as_posix()
        if p.is_dir():
            children = build_tree(p, q)
            if not q or q in p.name.lower() or children:
                nodes.append({"name": p.name, "path": rel, "type": "dir", "children": children})
        else:
            if not q or q in p.name.lower() or q in rel.lower():
                nodes.append({"name": p.name, "path": rel, "type": "file"})
    return nodes


def _ssh_probe(host: str, with_strata_log: bool = False) -> dict:
    extra = ""
    if with_strata_log:
        extra = (
            "echo '---STRATA---'\n"
            "tmux capture-pane -pt qwen4-omp-256k -S -25 2>/dev/null | tr -d '\\r' | tail -n 25 || true\n"
        )
    script = (
        "nvidia-smi --query-gpu=name,memory.used,memory.total,temperature.gpu,power.draw,utilization.gpu "
        "--format=csv,noheader,nounits | head -n1\n"
        "free -m | awk 'NR==2{print $3 \",\" $2}'\n"
        + extra
    )
    try:
        res = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", host, "tr -d '\\r' | bash"],
            input=script, text=True, capture_output=True, timeout=4,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        if res.returncode != 0:
            return {"ok": False, "err": f"rc={res.returncode}"}
        lines = [ln.strip() for ln in res.stdout.splitlines()]
        if len(lines) < 2:
            return {"ok": False, "err": "bad output"}
        g = [x.strip() for x in lines[0].split(",")]
        m = [x.strip() for x in lines[1].split(",")]
        info = {
            "ok": True,
            "name": g[0].replace("NVIDIA GeForce ", ""),
            "mem_used": int(float(g[1])),
            "mem_total": int(float(g[2])),
            "temp": float(g[3]),
            "power": float(g[4]),
            "util": int(float(g[5])),
            "ram_used_gb": round(int(m[0]) / 1024, 1),
            "ram_total_gb": round(int(m[1]) / 1024, 1),
        }
        if with_strata_log and "---STRATA---" in lines:
            idx = lines.index("---STRATA---")
            log = "\n".join(lines[idx + 1:])
            info["strata"] = _parse_strata_log(log)
        return info
    except Exception as exc:
        return {"ok": False, "err": exc.__class__.__name__}


def _parse_strata_log(text: str) -> dict:
    flat = re.sub(r"\s+", " ", text)
    done_m = re.findall(r"done:\s*(\d+)\s*tokens in\s*([\d.]+)\s*s\s*\(([\d.]+)\s*tok/s\)", flat)
    live_m = re.findall(r"([\d.]+)\s*tok/s", flat)
    cache_m = re.findall(r"expert cache\s*([\d.]+)%\s*hit", flat)
    prefill_m = re.findall(r"(?:prefill|prompt)[^\d]*([\d.]+)\s*tok/s", flat, re.I)
    out: dict = {}
    if done_m:
        toks, secs, tps = done_m[-1]
        out["decode_tps"] = float(tps)
        out["last_tokens"] = int(toks)
        out["last_sec"] = float(secs)
    elif live_m:
        out["decode_tps"] = float(live_m[-1])
    if prefill_m:
        out["prefill_tps"] = float(prefill_m[-1])
    if cache_m:
        out["cache_hit"] = float(cache_m[-1])
    return out


def _http_json(url: str, timeout: float = 1.5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def _refresh_status_sync() -> dict:
    llm = _http_json(LLM_HEALTH_URL, timeout=1.5)
    raw_sess = _http_json(f"{OPENCODE_URL}/session", timeout=1.5)
    sessions = []
    if isinstance(raw_sess, list):
        for s in raw_sess[:20]:
            if isinstance(s, dict) and s.get("id"):
                sessions.append({"id": s["id"], "title": s.get("title") or s["id"][:12]})
    return {
        "updated": datetime.datetime.now().strftime("%H:%M:%S"),
        "llm": llm,
        "sessions": sessions,
        "voice": VOICE_STATE,
    }


async def _status_poller():
    global STATUS_CACHE
    while True:
        try:
            STATUS_CACHE = await asyncio.to_thread(_refresh_status_sync)
        except Exception:
            pass
        await asyncio.sleep(3.0)


async def broadcast(event: str, payload: dict) -> None:
    msg = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    dead: list[asyncio.Queue[str]] = []
    for queue in list(SUBSCRIBERS):
        try:
            queue.put_nowait(msg)
        except asyncio.QueueFull:
            dead.append(queue)
    for queue in dead:
        SUBSCRIBERS.discard(queue)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _POLLER_TASK
    _POLLER_TASK = asyncio.create_task(_status_poller())
    yield
    if _POLLER_TASK:
        _POLLER_TASK.cancel()
    SUBSCRIBERS.clear()


app = FastAPI(title="Voice Cockpit Workspace", lifespan=lifespan)


@app.get("/api/health")
async def health():
    return {"status": "ok", "root": str(ROOT_DIR)}


@app.get("/api/status")
async def api_status():
    STATUS_CACHE["voice"] = VOICE_STATE
    return STATUS_CACHE


@app.post("/api/voice-status")
async def api_voice_status(body: VoiceStatusBody):
    VOICE_STATE["state"] = body.state
    if body.model:
        VOICE_STATE["model"] = body.model
    VOICE_STATE["text"] = body.text
    VOICE_STATE["detail"] = body.detail
    VOICE_STATE["time"] = datetime.datetime.now().strftime("%H:%M:%S")
    await broadcast("voice-status", VOICE_STATE)
    return {"ok": True}


@app.post("/api/select-session")
async def api_select_session(body: SelectSessionBody):
    try:
        req = urllib.request.Request(
            f"{OPENCODE_URL}/tui/select-session",
            data=json.dumps({"sessionID": body.sessionID}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0) as r:
            return {"ok": r.status < 300, "status": r.status}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


@app.get("/api/tree")
async def api_tree(q: str = Query(default="")):
    return {"root": str(ROOT_DIR), "tree": build_tree(ROOT_DIR, q)}


@app.get("/api/file")
async def api_file(path: str = Query(...)):
    target = safe_resolve(path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    ext = target.suffix.lower()
    rel = target.relative_to(ROOT_DIR).as_posix()
    enc = urllib.parse.quote(rel, safe="")
    size = target.stat().st_size
    if ext in IMAGE_EXTS:
        return {"kind": "image", "path": rel, "name": target.name, "size": size, "url": f"/api/raw?path={enc}"}
    if size > MAX_TEXT_BYTES:
        return {"kind": "too_large", "path": rel, "name": target.name, "size": size}
    try:
        content = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        content = target.read_text(encoding="utf-8", errors="replace")
    if ext in HTML_EXTS:
        return {"kind": "html", "ext": ext, "path": rel, "name": target.name, "size": size, "url": f"/api/raw?path={enc}", "content": content}
    kind = "markdown" if ext in MD_EXTS else "code"
    return {"kind": kind, "ext": ext, "path": rel, "name": target.name, "size": size, "content": content}


@app.get("/api/raw")
async def api_raw(path: str = Query(...)):
    target = safe_resolve(path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(target, media_type=media_type)


@app.get("/view-abs")
async def view_abs(path: str = Query(...)):
    """Serve any local file (image/video/audio/html/text) directly in place — zero copy/delete."""
    target = pathlib.Path(path).resolve()
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {target}")
    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(target, media_type=media_type)


@app.get("/browse", response_class=HTMLResponse)
async def browse_dir(dir: str = Query(default=None)):
    """Built-in instant dark directory browser (no throwaway HTML files needed)."""
    target = pathlib.Path(dir).resolve() if dir else ROOT_DIR
    if not target.exists() or not target.is_dir():
        raise HTTPException(status_code=404, detail=f"Directory not found: {target}")
    rows = []
    n_dirs = 0
    n_files = 0
    try:
        items = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except PermissionError:
        items = []
    for p in items:
        try:
            st = p.stat()
            mtime = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
            is_dir = p.is_dir()
            size_str = "-" if is_dir else _fmt_size(st.st_size)
        except OSError:
            is_dir = False
            size_str = "?"
            mtime = "?"
        if is_dir:
            n_dirs += 1
            href = f"/browse?dir={urllib.parse.quote(str(p), safe='')}"
            name_cell = f'<a class="dir" href="{href}">📁 {html.escape(p.name)}</a>'
            typ = "文件夹"
        else:
            n_files += 1
            ext_l = p.suffix.lower()
            if ext_l in IMAGE_EXTS | HTML_EXTS | {".mp4", ".webm", ".wav", ".mp3", ".m4a"}:
                fh = f"/view-abs?path={urllib.parse.quote(str(p), safe='')}"
                name_cell = f'<a class="dir" style="color:#7ee787;font-weight:400" href="{fh}">🖼 {html.escape(p.name)}</a>'
            else:
                name_cell = f'<span class="file">📄 {html.escape(p.name)}</span>'
            typ = ext_l or "文件"
        rows.append(f"<tr><td>{name_cell}</td><td class='m'>{html.escape(typ)}</td><td class='r'>{size_str}</td><td class='m'>{mtime}</td></tr>")

    parent = target.parent
    parent_link = ""
    if parent != target:
        ph = f"/browse?dir={urllib.parse.quote(str(parent), safe='')}"
        parent_link = f'<a class="btn" href="{ph}">⬆ 上一级</a>'

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>{html.escape(str(target))}</title>
<style>
  body{{margin:0;padding:14px 18px;background:#0f1117;color:#dce3f0;font:13px/1.45 "Segoe UI","Microsoft YaHei",sans-serif}}
  .hd{{display:flex;align-items:center;gap:10px;margin-bottom:8px;flex-wrap:wrap}}
  h2{{margin:0;font-size:16px;color:#fff;word-break:break-all}}
  .sub{{color:#7f8ca3;font-size:12px;margin-bottom:10px}}
  .btn{{background:#222836;color:#dce3f0;text-decoration:none;padding:4px 9px;border:1px solid #2e3646;border-radius:5px;font-size:12px}}
  .btn:hover{{border-color:#58a6ff;color:#fff}}
  table{{width:100%;border-collapse:collapse;font-size:12.5px}}
  th,td{{padding:6px 10px;border-bottom:1px solid #1e2433;text-align:left}}
  th{{color:#89b4fa;position:sticky;top:0;background:#161a23}}
  tr:hover td{{background:#1a2030}}
  a.dir{{color:#f2cc60;text-decoration:none;font-weight:600}}
  a.dir:hover{{text-decoration:underline}}
  .file{{color:#c9d4e8}}
  .m{{color:#7f8ca3;white-space:nowrap}}
  .r{{color:#9aa7bd;text-align:right;white-space:nowrap}}
</style></head><body>
<div class="hd"><h2>{html.escape(str(target))}</h2>{parent_link}</div>
<div class="sub">共 {n_dirs} 个文件夹，{n_files} 个文件 · 实时直读（无需生成临时 HTML）</div>
<table><thead><tr><th>名称</th><th>类型</th><th style="text-align:right">大小</th><th>修改时间</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></body></html>"""


def _fmt_size(n: int) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} B" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} GB"


@app.get("/api/events")
async def api_events(request: Request):
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
    SUBSCRIBERS.add(queue)

    async def gen():
        yield "event: hello\ndata: {\"ok\":true}\n\n"
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            SUBSCRIBERS.discard(queue)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.post("/api/push-file")
async def push_file(request: Request, path: str | None = Query(default=None)):
    rel_in = path
    if not rel_in:
        try:
            data = await request.json()
            rel_in = data.get("path")
        except Exception:
            pass
    if not rel_in:
        raise HTTPException(status_code=400, detail="Missing 'path' query param or JSON body")
    target = safe_resolve(rel_in)
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {rel_in}")
    rel = target.relative_to(ROOT_DIR).as_posix()
    await broadcast("push-file", {"path": rel})
    return JSONResponse({"ok": True, "path": rel, "clients": len(SUBSCRIBERS)})


@app.post("/api/push-url")
async def push_url(request: Request, url: str | None = Query(default=None)):
    u = url
    if not u:
        try:
            data = await request.json()
            u = data.get("url")
        except Exception:
            pass
    u = (u or "").strip()
    if not (u.startswith("http://") or u.startswith("https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")
    await broadcast("push-url", {"url": u})
    return JSONResponse({"ok": True, "url": u, "clients": len(SUBSCRIBERS)})


INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Voice Cockpit Workspace</title>
<style>
  :root {
    --bg: #0f1117; --panel: #161a23; --border: #262c3a;
    --text: #dce3f0; --muted: #7f8ca3; --accent: #58a6ff;
    --active: #1f2d45; --code-bg: #11141c; --ok: #3fb950; --warn: #f2cc60;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; height: 100%; overflow: hidden;
    background: var(--bg); color: var(--text);
    font: 13px/1.45 "Segoe UI", system-ui, -apple-system, sans-serif;
  }
  #app { display: flex; flex-direction: column; height: 100vh; }
  #top-pane { height: 28%; min-height: 95px; display: flex; flex-direction: column; background: var(--panel); }
  #splitter { height: 6px; cursor: row-resize; background: var(--border); flex: 0 0 6px; transition: background .15s; }
  #splitter:hover, #splitter.drag { background: var(--accent); }
  #bottom-pane { flex: 1; min-height: 140px; display: flex; flex-direction: column; background: var(--bg); overflow: hidden; }
  #monitor-pane {
    flex: 0 0 auto; border-top: 2px solid var(--border); background: #12151d;
    padding: 7px 9px 8px; display: flex; flex-direction: column; gap: 6px; max-height: 220px; overflow: hidden;
  }
  .voice-bar {
    display: flex; align-items: center; gap: 7px; background: var(--panel);
    border: 1px solid var(--border); border-radius: 6px; padding: 5px 9px; font-size: 12px;
  }
  .vdot { width: 9px; height: 9px; border-radius: 50%; background: #5a6578; flex: 0 0 9px; }
  .vdot.loading { background: var(--warn); }
  .vdot.recording { background: #f85149; box-shadow: 0 0 6px #f85149; }
  .vdot.transcribing { background: #58a6ff; }
  .vdot.sent { background: var(--ok); }
  .vdot.error { background: #f85149; }
  .v-state { font-weight: 600; color: #fff; flex: 0 0 auto; }
  .v-model { color: var(--muted); font-size: 11px; flex: 0 0 auto; }
  .v-text { color: #c9d4e8; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
  .v-time { color: var(--muted); font-size: 11px; flex: 0 0 auto; }
  .sess-head { display: flex; align-items: center; justify-content: space-between; font-size: 11.5px; color: var(--muted); }
  .sess-head b { color: #e8eef9; font-weight: 600; }
  .sess-grid { display: flex; flex-wrap: wrap; gap: 5px; overflow-y: auto; max-height: 110px; align-content: flex-start; }
  .sess-pill {
    background: #1c2230; color: #c7d2e5; border: 1px solid var(--border);
    border-radius: 6px; padding: 3px 8px; font-size: 11.5px; cursor: pointer;
    max-width: 190px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .sess-pill:hover { border-color: var(--accent); color: #fff; background: #243047; }
  .bar {
    display: flex; align-items: center; gap: 6px; padding: 6px 8px;
    border-bottom: 1px solid var(--border); background: var(--panel); flex: 0 0 auto;
  }
  .bar input {
    flex: 1; min-width: 70px; background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 5px; padding: 4px 8px; font-size: 12px; outline: none;
  }
  .bar input:focus { border-color: var(--accent); }
  .bar button {
    background: #222836; color: var(--text); border: 1px solid var(--border);
    border-radius: 5px; padding: 4px 8px; font-size: 12px; cursor: pointer; white-space: nowrap;
  }
  .bar button:hover { border-color: var(--accent); color: #fff; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: #555; flex: 0 0 8px; }
  .dot.ok { background: var(--ok); }
  #tree { flex: 1; overflow: auto; padding: 4px 4px 8px; }
  .node {
    display: flex; align-items: center; gap: 5px; padding: 3px 6px;
    border-radius: 4px; cursor: pointer; user-select: none; white-space: nowrap;
  }
  .node:hover { background: #1d2230; }
  .node.active { background: var(--active); color: #fff; }
  .node .icon { width: 14px; text-align: center; color: var(--muted); font-size: 11px; }
  .children { padding-left: 14px; }
  .hidden { display: none !important; }
  #preview-body { flex: 1; overflow: auto; position: relative; background: var(--code-bg); }
  #preview-title { color: var(--muted); font-size: 11px; max-width: 140px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .empty { color: var(--muted); padding: 20px; text-align: center; }
  table.code { border-collapse: collapse; width: 100%; font: 12.5px/1.55 "Cascadia Code", Consolas, monospace; }
  table.code td.ln {
    width: 1%; min-width: 38px; padding: 0 10px 0 8px; text-align: right;
    color: #56637a; user-select: none; border-right: 1px solid #1e2433; vertical-align: top;
  }
  table.code td.tx { padding: 0 12px; white-space: pre; }
  .tk-kw { color: #ff7b72; } .tk-str { color: #a5d6ff; } .tk-cm { color: #6e7d94; font-style: italic; } .tk-num { color: #f2cc60; }
  .md { padding: 14px 18px; max-width: 100%; line-height: 1.6; }
  .md h1, .md h2, .md h3 { margin: 14px 0 8px; color: #fff; border-bottom: 1px solid #222938; padding-bottom: 4px; }
  .md pre { background: #0c0f15; border: 1px solid var(--border); padding: 10px; border-radius: 6px; overflow: auto; }
  .md code { background: #1d2332; padding: 1px 5px; border-radius: 4px; font-family: "Cascadia Code", Consolas, monospace; font-size: 12px; }
  .md pre code { background: none; padding: 0; }
  .md blockquote { margin: 8px 0; padding: 4px 12px; border-left: 3px solid var(--accent); color: var(--muted); }
  .md ul { padding-left: 20px; }
  .md a { color: var(--accent); }
  .img-wrap { padding: 14px; text-align: center; }
  .img-wrap img { max-width: 100%; max-height: 60vh; border-radius: 6px; border: 1px solid var(--border); }
  .img-meta { margin-top: 8px; color: var(--muted); font-size: 12px; }
  iframe.web { width: 100%; height: 100%; border: 0; background: #fff; display: block; }
</style>
</head>
<body>
<div id="app">
  <div id="top-pane">
    <div class="bar">
      <span class="dot" id="sse-dot" title="SSE 状态"></span>
      <button id="btn-mode-mon" title="显示 Basalt 监视页">Basalt 监视</button>
      <button id="btn-mode-tree" title="切换回目录树">目录树</button>
      <input id="search" type="text" class="hidden" placeholder="过滤当前目录文件名..." />
      <button id="btn-refresh" title="刷新">刷新</button>
    </div>
    <iframe id="top-frame" class="web" src="http://127.0.0.1:18080/"></iframe>
    <div id="tree" class="hidden"></div>
  </div>
  <div id="splitter"></div>
  <div id="bottom-pane">
    <div class="bar">
      <span id="preview-title">未打开</span>
      <button id="btn-toggle-src" class="hidden">源码</button>
      <input id="url-input" type="text" placeholder="输入 URL 或用 /browse?dir=C:/" />
      <button id="btn-go">打开</button>
    </div>
    <div id="preview-body"><div class="empty">点击上方文件，或由 OpenCode 推送文件 / 目录 / 网页</div></div>
  </div>
  <div id="monitor-pane">
    <div class="voice-bar">
      <span class="vdot idle" id="v-dot"></span>
      <span class="v-state" id="v-state">待命</span>
      <span class="v-model" id="v-model">—</span>
      <span class="v-text" id="v-text">按住 F9 说话</span>
      <span class="v-time" id="v-time"></span>
    </div>
    <div class="sess-head">
      <span>历史对话（点击切换）· <b id="m-model">—</b> · CTX <b id="m-ctx">—</b></span>
      <span id="m-time">--:--:--</span>
    </div>
    <div class="sess-grid" id="sess-list"><span class="v-model">暂无</span></div>
  </div>
</div>
<script>
const $ = (s) => document.querySelector(s);
let activePath = "", lastHtmlData = null, showingSource = false;
const expanded = new Set();

function esc(s) {
  return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
}

const TOKEN_RE = /(#.*$|\/\/.*$)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|\b(def|class|return|import|from|async|await|if|elif|else|for|while|try|except|finally|with|as|pass|raise|const|let|var|function|export|true|false|null|None|True|False|param|foreach)\b|\b(\d+(?:\.\d+)?)\b/g;

function highlightLine(line) {
  let out = "", last = 0, m;
  TOKEN_RE.lastIndex = 0;
  while ((m = TOKEN_RE.exec(line)) !== null) {
    out += esc(line.slice(last, m.index));
    const cls = m[1] ? "tk-cm" : m[2] ? "tk-str" : m[3] ? "tk-kw" : "tk-num";
    out += `<span class="${cls}">${esc(m[0])}</span>`;
    last = m.index + m[0].length;
  }
  return out + esc(line.slice(last));
}

function renderMarkdown(src) {
  const blocks = src.replace(/\r\n/g, "\n").split("```");
  return blocks.map((blk, i) => {
    if (i % 2 === 1) {
      const nl = blk.indexOf("\n");
      return `<pre><code>${esc(nl >= 0 ? blk.slice(nl + 1) : blk)}</code></pre>`;
    }
    const lines = blk.split("\n").map((ln) => {
      if (/^###\s+/.test(ln)) return `<h3>${esc(ln.slice(4))}</h3>`;
      if (/^##\s+/.test(ln)) return `<h2>${esc(ln.slice(3))}</h2>`;
      if (/^#\s+/.test(ln)) return `<h1>${esc(ln.slice(2))}</h1>`;
      if (/^>\s?/.test(ln)) return `<blockquote>${esc(ln.slice(2))}</blockquote>`;
      if (/^[-*]\s+/.test(ln)) return `<li>${inlineMd(ln.slice(2))}</li>`;
      if (!ln.trim()) return "";
      return `<p>${inlineMd(ln)}</p>`;
    });
    return lines.join("\n").replace(/(<li>.*<\/li>\n?)+/g, (m) => `<ul>${m}</ul>`);
  }).join("\n");
}

function inlineMd(s) {
  return esc(s)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)]+)\)/g, '<a href="$2" target="_blank">$1</a>');
}

function renderCode(text) {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  return `<table class="code">${lines.map((ln, i) => `<tr><td class="ln">${i + 1}</td><td class="tx">${highlightLine(ln)}</td></tr>`).join("")}</table>`;
}

function renderHtmlView() {
  if (!lastHtmlData) return;
  const body = $("#preview-body");
  if (showingSource) {
    $("#btn-toggle-src").textContent = "预览";
    body.innerHTML = renderCode(lastHtmlData.content);
  } else {
    $("#btn-toggle-src").textContent = "源码";
    body.innerHTML = `<iframe class="web" src="${lastHtmlData.url}"></iframe>`;
  }
}

function renderTreeNodes(nodes, container, autoExpand) {
  for (const n of nodes) {
    const row = document.createElement("div");
    row.className = "node" + (n.path === activePath ? " active" : "");
    row.dataset.path = n.path;
    if (n.type === "dir") {
      const isOpen = autoExpand || expanded.has(n.path);
      row.innerHTML = `<span class="icon">${isOpen ? "▾" : "▸"}</span><span>${esc(n.name)}</span>`;
      const kids = document.createElement("div");
      kids.className = "children" + (isOpen ? "" : " hidden");
      row.onclick = () => {
        const nowOpen = kids.classList.toggle("hidden") === false;
        row.querySelector(".icon").textContent = nowOpen ? "▾" : "▸";
        if (nowOpen) expanded.add(n.path); else expanded.delete(n.path);
      };
      container.appendChild(row);
      container.appendChild(kids);
      renderTreeNodes(n.children || [], kids, autoExpand);
    } else {
      row.innerHTML = `<span class="icon">·</span><span>${esc(n.name)}</span>`;
      row.onclick = () => openFile(n.path);
      container.appendChild(row);
    }
  }
}

async function loadTree() {
  const q = $("#search").value.trim();
  const r = await fetch(`/api/tree?q=${encodeURIComponent(q)}`);
  const d = await r.json();
  const tree = $("#tree");
  tree.innerHTML = "";
  renderTreeNodes(d.tree || [], tree, Boolean(q));
}

async function openFile(relPath) {
  activePath = relPath;
  lastHtmlData = null;
  showingSource = false;
  $("#btn-toggle-src").classList.add("hidden");
  document.querySelectorAll(".node").forEach((el) => el.classList.toggle("active", el.dataset.path === relPath));
  $("#preview-title").textContent = relPath;
  const r = await fetch(`/api/file?path=${encodeURIComponent(relPath)}`);
  if (!r.ok) { $("#preview-body").innerHTML = `<div class="empty">无法读取: ${esc(relPath)}</div>`; return; }
  const d = await r.json();
  const body = $("#preview-body");
  if (d.kind === "html") {
    lastHtmlData = d;
    $("#btn-toggle-src").classList.remove("hidden");
    renderHtmlView();
  } else if (d.kind === "image") {
    body.innerHTML = `<div class="img-wrap"><img src="${d.url}" alt="${esc(d.name)}" /><div class="img-meta">${esc(d.path)} · ${(d.size / 1024).toFixed(1)} KB</div></div>`;
  } else if (d.kind === "markdown") {
    body.innerHTML = `<div class="md">${renderMarkdown(d.content)}</div>`;
  } else if (d.kind === "code") {
    body.innerHTML = renderCode(d.content);
  } else {
    body.innerHTML = `<div class="empty">文件过大 (${(d.size / 1024 / 1024).toFixed(2)} MB)</div>`;
  }
  body.scrollTop = 0;
}

function openUrl(url) {
  const u = (url || "").trim();
  if (!u) return;
  lastHtmlData = null;
  $("#btn-toggle-src").classList.add("hidden");
  $("#url-input").value = u;
  $("#preview-title").textContent = "WEB";
  $("#preview-body").innerHTML = `<iframe class="web" src="${esc(u)}"></iframe>`;
}

const VOICE_LABELS = {
  idle: "待命", loading: "加载中", recording: "录音中",
  transcribing: "转写中", sent: "已发送", error: "错误"
};

function renderVoice(v) {
  if (!v) return;
  const st = v.state || "idle";
  const dot = $("#v-dot");
  dot.className = "vdot " + st;
  $("#v-state").textContent = VOICE_LABELS[st] || st;
  $("#v-model").textContent = v.model ? `[${v.model}]` : "";
  $("#v-text").textContent = v.text || v.detail || "按住 F9 说话";
  $("#v-text").title = v.text || v.detail || "";
  $("#v-time").textContent = v.time || "";
}

async function refreshStatus() {
  try {
    const r = await fetch("/api/status");
    const d = await r.json();
    $("#m-time").textContent = d.updated || "--:--:--";
    $("#m-model").textContent = (d.llm && d.llm.model) ? d.llm.model : "DOWN";
    $("#m-ctx").textContent = (d.llm && d.llm.max_context) ? `${Math.round(d.llm.max_context / 1024)}K` : "—";
    renderVoice(d.voice);
    const sl = $("#sess-list");
    const list = d.sessions || [];
    if (!list.length) {
      sl.innerHTML = `<span class="v-model">暂无</span>`;
    } else {
      sl.innerHTML = list.map(s => `<button class="sess-pill" data-sid="${esc(s.id)}" title="${esc(s.title)}">${esc(s.title)}</button>`).join("");
      sl.querySelectorAll(".sess-pill").forEach(btn => {
        btn.onclick = () => fetch("/api/select-session", {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({sessionID: btn.dataset.sid})
        });
      });
    }
  } catch (e) {}
}

// Draggable splitter
const splitter = $("#splitter");
const topPane = $("#top-pane");
let dragging = false;
splitter.addEventListener("mousedown", () => { dragging = true; splitter.classList.add("drag"); });
window.addEventListener("mouseup", () => { dragging = false; splitter.classList.remove("drag"); });
window.addEventListener("mousemove", (e) => {
  if (!dragging) return;
  const pct = Math.min(68, Math.max(12, (e.clientY / window.innerHeight) * 100));
  topPane.style.height = `${pct}%`;
});

let topMode = "monitor";
function setTopMode(mode) {
  topMode = mode;
  const isMon = mode === "monitor";
  $("#top-frame").classList.toggle("hidden", !isMon);
  $("#tree").classList.toggle("hidden", isMon);
  $("#search").classList.toggle("hidden", isMon);
  $("#btn-mode-mon").style.borderColor = isMon ? "var(--accent)" : "";
  $("#btn-mode-tree").style.borderColor = !isMon ? "var(--accent)" : "";
  if (!isMon) loadTree();
}

$("#btn-mode-mon").onclick = () => setTopMode("monitor");
$("#btn-mode-tree").onclick = () => setTopMode("tree");
$("#btn-refresh").onclick = () => {
  if (topMode === "monitor") {
    $("#top-frame").src = "http://127.0.0.1:18080/?t=" + Date.now();
  } else {
    loadTree();
  }
};
$("#btn-toggle-src").onclick = () => { showingSource = !showingSource; renderHtmlView(); };
$("#search").addEventListener("input", loadTree);
$("#btn-go").onclick = () => openUrl($("#url-input").value);
$("#url-input").addEventListener("keydown", (e) => { if (e.key === "Enter") openUrl($("#url-input").value); });

const es = new EventSource("/api/events");
es.onopen = () => $("#sse-dot").classList.add("ok");
es.onerror = () => $("#sse-dot").classList.remove("ok");
es.addEventListener("push-file", (e) => { const d = JSON.parse(e.data); if (d.path) { loadTree(); openFile(d.path); } });
es.addEventListener("push-url", (e) => { const d = JSON.parse(e.data); if (d.url) openUrl(d.url); });
es.addEventListener("voice-status", (e) => { renderVoice(JSON.parse(e.data)); });

setTopMode("monitor");
refreshStatus();
setInterval(refreshStatus, 3000);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index():
    return INDEX_HTML


def main() -> int:
    global ROOT_DIR
    ap = argparse.ArgumentParser(description="Voice Cockpit Lightweight Web Workspace")
    ap.add_argument("--root", default=os.getcwd())
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    args = ap.parse_args()
    ROOT_DIR = pathlib.Path(args.root).resolve()
    print(f"[workspace] Serving root={ROOT_DIR} at http://{args.host}:{args.port}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
