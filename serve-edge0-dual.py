"""Resident Dual-PC OpenAI-Compatible API Server + Built-in Live Monitor for Edge0-145B.

Listens on 0.0.0.0:8081 by default:
  - OpenAI API : http://<host>:8081/v1
  - Live Status: http://<host>:8081/status
  - Capabilities: http://<host>:8081/capabilities

Configure host/tail paths via `.local/edge0.json` (see `examples/edge0.example.json`),
`--config <path>`, or environment variables (`EDGE0_*`).
"""
import argparse
import collections
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_ROOT))
from tunnel_config import read_expert_profile

MODEL_HEAD = Path(os.environ.get("EDGE0_HEAD_MODEL", r"D:\Models\Edge0-145B-q3k"))
MODEL_TAIL = os.environ.get("EDGE0_TAIL_MODEL", r"D:\Models\Edge0-145B-q3k")
HEAD_ENGINE = Path(os.environ.get("EDGE0_HEAD_ENGINE", str(REPO_ROOT / "artifacts" / "edge0-sm120" / "strata.exe")))
HEAD_BRIDGE = Path(os.environ.get("EDGE0_HEAD_BRIDGE", str(REPO_ROOT / "artifacts" / "shm-tools" / "strata_bridge.exe")))
HEAD_CUDA_DLL = os.environ.get("EDGE0_HEAD_CUDA_DLL", "")
TAIL_CUDA_DLL = os.environ.get("EDGE0_TAIL_CUDA_DLL", "")
TAIL_DIR = os.environ.get("EDGE0_TAIL_DIR", r"D:\Edge0-Tunnel")
TAIL_PYTHON = os.environ.get("EDGE0_TAIL_PYTHON", "python")
TOOLS_DIR = os.environ.get("EDGE0_TOOLS_DIR", str(REPO_ROOT / "upstream" / "edge0-strata" / "tools"))
SSH_USER = os.environ.get("EDGE0_SSH_USER", "user")
SSH_KEY = os.environ.get("EDGE0_SSH_KEY", "")
TAIL_IP = os.environ.get("EDGE0_TAIL_IP", "10.77.0.2")
BRIDGE_PORT = int(os.environ.get("EDGE0_BRIDGE_PORT", "55009"))
MODEL_ID = os.environ.get("EDGE0_MODEL_ID", "edge0-145b-q3k")
LAN_IP = os.environ.get("EDGE0_LAN_IP", "")
Tokenizer = None


def _detect_lan_ip() -> str:
    if LAN_IP:
        return LAN_IP
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _ssh_base_args(connect_timeout: int | None = None, batch_mode: bool = False):
    cmd = ["ssh", "-o", "StrictHostKeyChecking=no"]
    if SSH_KEY:
        cmd.extend(["-i", SSH_KEY])
    if connect_timeout is not None:
        cmd.extend(["-o", f"ConnectTimeout={connect_timeout}"])
    if batch_mode:
        cmd.extend(["-o", "BatchMode=yes"])
    return cmd


def _scp_base_args():
    cmd = ["scp", "-o", "Compression=no", "-o", "StrictHostKeyChecking=no"]
    if SSH_KEY:
        cmd.extend(["-i", SSH_KEY])
    return cmd


def _resolve_repo_path(val: str) -> Path:
    p = Path(val)
    return p if p.is_absolute() else (REPO_ROOT / p)


def apply_runtime_config(config_path: str = ""):
    global MODEL_HEAD, MODEL_TAIL, HEAD_ENGINE, HEAD_BRIDGE
    global HEAD_CUDA_DLL, TAIL_CUDA_DLL, TAIL_DIR, TAIL_PYTHON, TOOLS_DIR
    global SSH_USER, SSH_KEY, TAIL_IP, BRIDGE_PORT, MODEL_ID, LAN_IP, Tokenizer

    cfg_file = Path(config_path) if config_path else (REPO_ROOT / ".local" / "edge0.json")
    if cfg_file.exists():
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        if cfg.get("head_model_dir"):
            MODEL_HEAD = _resolve_repo_path(cfg["head_model_dir"])
        if cfg.get("tail_model_dir"):
            MODEL_TAIL = cfg["tail_model_dir"]
        if cfg.get("head_engine"):
            HEAD_ENGINE = _resolve_repo_path(cfg["head_engine"])
        if cfg.get("head_bridge"):
            HEAD_BRIDGE = _resolve_repo_path(cfg["head_bridge"])
        if cfg.get("head_cuda_dll_dir"):
            HEAD_CUDA_DLL = cfg["head_cuda_dll_dir"]
        if cfg.get("tail_cuda_dll_dir"):
            TAIL_CUDA_DLL = cfg["tail_cuda_dll_dir"]
        if cfg.get("tail_dir"):
            TAIL_DIR = cfg["tail_dir"]
        if cfg.get("tail_python"):
            TAIL_PYTHON = cfg["tail_python"]
        if cfg.get("tools_dir"):
            TOOLS_DIR = str(_resolve_repo_path(cfg["tools_dir"]))
        if cfg.get("ssh_user"):
            SSH_USER = cfg["ssh_user"]
        if cfg.get("ssh_key"):
            SSH_KEY = cfg["ssh_key"]
        if cfg.get("tail_ip"):
            TAIL_IP = cfg["tail_ip"]
        if cfg.get("bridge_port"):
            BRIDGE_PORT = int(cfg["bridge_port"])
        if cfg.get("model_id"):
            MODEL_ID = cfg["model_id"]
        if cfg.get("lan_ip"):
            LAN_IP = cfg["lan_ip"]

    if TOOLS_DIR and TOOLS_DIR not in sys.path:
        sys.path.insert(0, TOOLS_DIR)
    from strata_tokenizer import Tokenizer as _Tokenizer
    Tokenizer = _Tokenizer


def slice_profiles(cut: int):
    prof = read_expert_profile(MODEL_HEAD / "profile.bin", layers=48, experts_per_layer=512)
    head_pairs = [(l, e) for (l, e) in prof["pairs"] if l < cut]
    tail_pairs = [(l, e) for (l, e) in prof["pairs"] if l >= cut]

    def write_strp(path: Path, pairs):
        hdr = struct.pack("<4s5I", b"STRP", 1, 48, 512, len(pairs), len(pairs))
        body = b"".join(struct.pack("<HH", l, e) for (l, e) in pairs)
        path.write_bytes(hdr + body)

    hp = MODEL_HEAD / f"profile-head-0-{cut}.bin"
    tp = MODEL_HEAD / f"profile-tail-{cut}-48.bin"
    write_strp(hp, head_pairs)
    write_strp(tp, tail_pairs)
    tail_model_scp = MODEL_TAIL.replace("\\", "/").rstrip("/")
    subprocess.run(
        _scp_base_args() + [str(tp), f"{SSH_USER}@{TAIL_IP}:{tail_model_scp}/{tp.name}"],
        check=True,
    )
    return hp, tp.name


def format_chat_prompt(messages, enable_thinking: bool = True, tools=None) -> str:
    parts = []
    tools_block = ""
    if tools and isinstance(tools, list):
        tool_defs = "\n".join(json.dumps(t, ensure_ascii=False) for t in tools)
        tools_block = (
            "\n\n# Tools\n\nYou may call one or more functions to assist with the user query.\n"
            "You are provided with function signatures within <tools></tools> XML tags:\n<tools>\n"
            f"{tool_defs}\n</tools>\n\n"
            "For each function call, return a json object with function name and arguments within <tool_call></tool_call> XML tags:\n"
            "<tool_call>\n{\"name\": <function-name>, \"arguments\": <args-json-object>}\n</tool_call>"
        )

    has_system = any(m.get("role") == "system" for m in messages)
    if tools_block and not has_system:
        parts.append(f"<|im_start|>system\nYou are a helpful assistant.{tools_block}<|im_end|>\n")

    system_injected = False
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content")
        if content is None:
            content = ""
        elif isinstance(content, list):
            content = "".join(
                p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
            )
        if role == "system" and tools_block and not system_injected:
            content = content + tools_block
            system_injected = True
        if role == "tool":
            parts.append(f"<|im_start|>user\n<tool_response>\n{content}\n</tool_response><|im_end|>\n")
            continue
        if role == "assistant" and msg.get("tool_calls"):
            tc_chunks = []
            for tc in msg["tool_calls"]:
                fn = tc.get("function", {})
                args_val = fn.get("arguments", "{}")
                if isinstance(args_val, str):
                    try:
                        args_val = json.loads(args_val)
                    except Exception:
                        pass
                tc_chunks.append(f"<tool_call>\n{json.dumps({'name': fn.get('name', ''), 'arguments': args_val}, ensure_ascii=False)}\n</tool_call>")
            if content:
                content = content + "\n" + "\n".join(tc_chunks)
            else:
                content = "\n".join(tc_chunks)
        parts.append(f"<|im_start|>{role}\n{content}<|im_end|>\n")

    if enable_thinking:
        parts.append("<|im_start|>assistant\n<think>\n")
    else:
        parts.append("<|im_start|>assistant\n<think>\n\n</think>\n\n")
    return "".join(parts)


def extract_tool_calls(text: str):
    import re
    calls = []
    for m in re.finditer(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text, re.S):
        try:
            obj = json.loads(m.group(1))
            name = obj.get("name")
            args = obj.get("arguments", {})
            if name:
                calls.append({
                    "id": f"call_{uuid.uuid4().hex[:12]}",
                    "type": "function",
                    "function": {
                        "name": str(name),
                        "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
                    },
                })
        except Exception:
            pass
    cleaned = re.sub(r"<tool_call>.*?</tool_call>", "", text, flags=re.S).strip() if calls else text
    return cleaned, calls


class ResidentEdge0Cluster:
    def __init__(
        self,
        cut: int,
        latent_fmt: str,
        context: int,
        kv: str,
        head_vram_reserve: int,
        tail_vram_reserve: int,
        head_ram_gib: int = 46,
        tail_ram_gib: int = 18,
        spec: int = 4,
        spec_min_p: float = 0.5,
        head_ple_io: str = "mmap",
        tail_ple_io: str = "direct",
        head_pin_gib: float = 28.0,
        tail_pin_gib: float = 10.0,
    ):
        self.cut = cut
        self.latent_fmt = latent_fmt
        self.context = context
        self.kv = kv
        self.head_vram_reserve = head_vram_reserve
        self.tail_vram_reserve = tail_vram_reserve
        self.head_ram_gib = head_ram_gib
        self.tail_ram_gib = tail_ram_gib
        self.spec = spec
        self.spec_min_p = spec_min_p
        self.head_ple_io = head_ple_io
        self.tail_ple_io = tail_ple_io
        self.head_pin_gib = head_pin_gib
        self.tail_pin_gib = tail_pin_gib
        self.run_id = uuid.uuid4().hex
        self.lock = threading.Lock()
        self.tok = Tokenizer.from_gguf(str(MODEL_HEAD / "model-skeleton.gguf"))

        # Resolve real special token IDs directly from GGUF special_tokens table
        sp = getattr(self.tok, "special_tokens", {}) or {}
        eos_ids = [sp[s] for s in ("<|im_end|>", "<|endoftext|>") if s in sp]
        self.eos_ids = sorted(set(eos_ids)) or [248046, 248044]
        self.eos_csv = ",".join(str(x) for x in self.eos_ids)
        self.close_think_id = sp.get("</think>", 248069)
        self.open_think_id = sp.get("<think>", 248068)

        self.tail_proc = None
        self.head_bridge = None
        self.head_proc = None
        self.head_cache = {}
        self.tail_cache = {}
        self.requests_served = 0
        self.last_metrics = {}
        self.phase = "loading"
        self.live_req = {}
        self.history = collections.deque(maxlen=20)
        self.hw_telemetry = {"head": {}, "tail": {}, "updated_at": 0}
        self._stop_telemetry = False
        self._tail_ready_ev = threading.Event()
        self._bridge_listening_ev = threading.Event()
        threading.Thread(target=self._telemetry_loop, daemon=True).start()

    def _local_mem(self):
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
                (k, ctypes.c_uint64) for k in ("total", "available", "page_total", "page_available", "virtual_total", "virtual_available", "virtual_extended")
            ]
        m = MemoryStatus()
        m.length = ctypes.sizeof(m)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return {"ram_used_gib": round((m.total - m.available) / (1024**3), 1), "ram_total_gib": round(m.total / (1024**3), 1)}
        return {}

    def _parse_smi(self, out: str):
        lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
        if not lines:
            return None
        p = [x.strip() for x in lines[0].split(",")]
        if len(p) < 5:
            return None
        try:
            return {
                "online": True, "name": p[0], "gpu_util_pct": int(float(p[1])),
                "vram_used_mib": int(float(p[2])), "vram_total_mib": int(float(p[3])),
                "temp_c": int(float(p[4])),
            }
        except Exception:
            return None

    def _telemetry_loop(self):
        q = "nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits"
        cflag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        while not self._stop_telemetry:
            head_hw = {"online": False}
            tail_hw = {"online": False}
            try:
                r = subprocess.run(q, shell=True, capture_output=True, text=True, timeout=3, creationflags=cflag)
                g = self._parse_smi(r.stdout)
                if g:
                    head_hw = g
                head_hw.update(self._local_mem())
            except Exception:
                pass
            try:
                remote_cmd = (
                    "nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits "
                    f"& \"{TAIL_PYTHON}\" -c "
                    "\"import ctypes; from ctypes import wintypes; "
                    "class M(ctypes.Structure): _fields_=[('l',wintypes.DWORD),('d',wintypes.DWORD)]+[(k,ctypes.c_uint64) for k in 'abcdefg']; "
                    "m=M(); m.l=ctypes.sizeof(m); ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)); "
                    "print(f'RAM:{(m.a-m.b)/(1024**3):.1f},{m.a/(1024**3):.1f}')\""
                )
                r = subprocess.run(
                    _ssh_base_args(connect_timeout=2, batch_mode=True) + [f"{SSH_USER}@{TAIL_IP}", remote_cmd],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, creationflags=cflag,
                )
                g = self._parse_smi(r.stdout)
                if g:
                    tail_hw = g
                for ln in (r.stdout or "").splitlines():
                    if ln.startswith("RAM:"):
                        ru, rt = ln[4:].split(",")
                        tail_hw["ram_used_gib"] = float(ru)
                        tail_hw["ram_total_gib"] = float(rt)
            except Exception:
                pass
            self.hw_telemetry = {"head": head_hw, "tail": tail_hw, "updated_at": int(time.time())}
            time.sleep(3)

    def start(self):
        hp, tp_name = slice_profiles(self.cut)
        lat_file = "./latent_dense_q8.bin" if self.latent_fmt == "8" else "./latent_dense_q4.bin"

        # Clean up any stale tail worker first
        subprocess.run(
            _ssh_base_args() + [f"{SSH_USER}@{TAIL_IP}",
             "taskkill /F /IM strata.exe /IM strata_bridge.exe 2>nul & exit /b 0"],
            check=False,
        )

        tail_dir_win = TAIL_DIR.replace("/", "\\").rstrip("\\")
        tail_dir_scp = TAIL_DIR.replace("\\", "/").rstrip("/")
        tail_script = f"""
import os, subprocess, sys
os.chdir(r"{MODEL_TAIL}")
env = dict(os.environ)
env["PATH"] = r"{TAIL_CUDA_DLL};{tail_dir_win};" + env.get("PATH", "")
env.update({{
    "STRATA_LATENT_DENSE": "{lat_file}",
    "STRATA_LATENT_DENSE_FMT": "{self.latent_fmt}",
    "STRATA_LATENT_A": "./experts.bin",
    "STRATA_LATENT_LABELS": "./labels.bin",
    "STRATA_EMBED_VRAM": "0",
    "STRATA_LATENT_FUSED": "1",
    "STRATA_LATENT_FUSED_DU": "1",
    "STRATA_LATENT_U_GPU": "1",
    "STRATA_LAT_FUSED_Q3K": "1",
    "STRATA_TUNNEL_RUN": "{self.run_id}",
    "STRATA_TUNNEL_ROLE": "tail",
    "STRATA_TUNNEL_CUT": "{self.cut}",
    "STRATA_TUNNEL_RESIDENT": "1",
    "STRATA_TUNNEL_PREFILL_ROWS": "512",
    "STRATA_TUNNEL_CACHE_SCOPE": "stage",
    "STRATA_TUNNEL_MEMORY_SCOPE": "stage",
    "STRATA_TUNNEL_DRAFT_MTP": "1",
    "STRATA_PARTIAL_PIN": "1",
    "STRATA_PARTIAL_PIN_GIB": "{self.tail_pin_gib}",
    "STRATA_KV_GROW": "0",
    "CUDA_VISIBLE_DEVICES": "0",
}})
bridge = subprocess.Popen(
    [r"{tail_dir_win}\\strata_bridge.exe", "tcp-listen-resident", "{self.run_id}", "{BRIDGE_PORT}", "{TAIL_IP}"],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
)
import threading as _th
for line in bridge.stdout:
    print("[TAIL-BRIDGE]", line.rstrip(), flush=True)
    if "BRIDGE_LISTENING" in line:
        break
def _drain_b():
    for _l in bridge.stdout:
        print("[TAIL-BRIDGE]", _l.rstrip(), flush=True)
_th.Thread(target=_drain_b, daemon=True).start()
args = [
    r"{tail_dir_win}\\strata.exe", "--serve",
    "--pack", ".", "--native", "./model-skeleton.gguf", "--native-dense-gguf", "./model-skeleton.gguf",
    "--ple-gguf", "./ple-fp8.gguf", "--ple-io", "{self.tail_ple_io}",
    "--expert-profile", "./{tp_name}", "--expert-cache", "auto",
    "--resident-experts", "--resident-budget-gib", "{self.tail_ram_gib}",
    "--prefill", "512", "--pcie-frac", "0.2",
    "--spec", "{self.spec}", "--spec-min-p", "{self.spec_min_p}", "--suffix-draft", "0",
    "--max-context", "{self.context}", "--kv", "{self.kv}",
    "--vram-reserve-mib", "{self.tail_vram_reserve}", "--pool-workers", "5", "--pcie-mode", "dma",
    "--adapt-every", "4", "--adapt-swaps", "32", "--adapt-async", "0", "--no-prefill-borrow",
]
w = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
for line in w.stdout:
    print("[TAIL]", line.rstrip(), flush=True)
rc = w.wait()
bridge.terminate()
print(f"[TAIL-EXIT] rc={{rc}}", flush=True)
sys.exit(rc)
"""
        tmp_tail = Path(tempfile.gettempdir()) / "tail_edge0_resident.py"
        tmp_tail.write_text(tail_script, encoding="utf-8")
        subprocess.run(
            _scp_base_args() + [str(tmp_tail), f"{SSH_USER}@{TAIL_IP}:{tail_dir_scp}/tail_edge0_resident.py"],
            check=True,
        )

        self.tail_proc = subprocess.Popen(
            _ssh_base_args() + [
             "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
             f"{SSH_USER}@{TAIL_IP}",
             f"\"{TAIL_PYTHON}\" -u \"{tail_dir_win}\\tail_edge0_resident.py\""],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )

        def pump_tail():
            for line in self.tail_proc.stdout:
                s = line.rstrip()
                if "BRIDGE_LISTENING" in s:
                    self._bridge_listening_ev.set()
                elif "[TAIL] SHM_CACHE " in s:
                    parts = s.split("SHM_CACHE ", 1)[1].split()
                    if len(parts) >= 5:
                        self.tail_cache = {
                            "gpu_experts": int(parts[0]),
                            "ram_experts": int(parts[2]),
                            "ram_gib": round(int(parts[4]) / (1024**3), 2),
                        }
                elif "[TAIL] SHM_READY tail " in s:
                    self._tail_ready_ev.set()
                if any(k in s for k in ("BRIDGE_", "SHM_", "expert cache ", "resident RAM", "TAIL-EXIT", "error", "Error", "no VRAM")):
                    print(s, flush=True)

        threading.Thread(target=pump_tail, daemon=True).start()
        if not self._bridge_listening_ev.wait(30):
            raise RuntimeError("Tail bridge did not listen within 30s")

        self.head_bridge = subprocess.Popen(
            [str(HEAD_BRIDGE), "tcp-connect-resident", self.run_id, str(BRIDGE_PORT), TAIL_IP],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        for line in self.head_bridge.stdout:
            s = line.rstrip()
            print("[HEAD-BRIDGE]", s, flush=True)
            if "BRIDGE_READY" in s:
                break

        def drain_bridge():
            for line in self.head_bridge.stdout:
                pass
        threading.Thread(target=drain_bridge, daemon=True).start()

        head_env = dict(os.environ)
        head_env["PATH"] = f"{HEAD_CUDA_DLL};{HEAD_ENGINE.parent};" + head_env.get("PATH", "")
        head_env.update({
            "STRATA_LATENT_DENSE": lat_file,
            "STRATA_LATENT_DENSE_FMT": self.latent_fmt,
            "STRATA_LATENT_A": "./experts.bin",
            "STRATA_LATENT_LABELS": "./labels.bin",
            "STRATA_EMBED_VRAM": "0",
            "STRATA_LATENT_FUSED": "1",
            "STRATA_LATENT_FUSED_DU": "1",
            "STRATA_LATENT_U_GPU": "1",
            "STRATA_LAT_FUSED_Q3K": "1",
            "STRATA_TUNNEL_RUN": self.run_id,
            "STRATA_TUNNEL_ROLE": "head",
            "STRATA_TUNNEL_CUT": str(self.cut),
            "STRATA_TUNNEL_RESIDENT": "1",
            "STRATA_TUNNEL_PREFILL_ROWS": "512",
            "STRATA_TUNNEL_CACHE_SCOPE": "stage",
            "STRATA_TUNNEL_MEMORY_SCOPE": "stage",
            "STRATA_TUNNEL_DRAFT_MTP": "1",
            "STRATA_PARTIAL_PIN": "1",
            "STRATA_PARTIAL_PIN_GIB": str(self.head_pin_gib),
            "STRATA_KV_GROW": "0",
            "CUDA_VISIBLE_DEVICES": "0",
        })
        head_args = [
            str(HEAD_ENGINE), "--serve",
            "--pack", ".", "--native", "./model-skeleton.gguf", "--native-dense-gguf", "./model-skeleton.gguf",
            "--ple-gguf", "./ple-fp8.gguf", "--ple-io", self.head_ple_io,
            "--expert-profile", f"./{hp.name}", "--expert-cache", "auto",
            "--resident-experts", "--resident-budget-gib", str(self.head_ram_gib),
            "--prefill", "512", "--pcie-frac", "0.25",
            "--spec", str(self.spec), "--spec-min-p", str(self.spec_min_p), "--suffix-draft", "0", "--mtp", "./mtp",
            "--max-context", str(self.context), "--kv", self.kv,
            "--vram-reserve-mib", str(self.head_vram_reserve), "--pool-workers", "5", "--pcie-mode", "dma",
            "--adapt-every", "4", "--adapt-swaps", "32", "--adapt-async", "0", "--no-prefill-borrow",
        ]
        self.head_proc = subprocess.Popen(
            head_args, cwd=str(MODEL_HEAD), env=head_env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )

        head_ready = False
        head_tail_lines = []
        while True:
            line = self.head_proc.stdout.readline()
            if not line:
                break
            s = line.rstrip()
            head_tail_lines.append(s)
            if len(head_tail_lines) > 30:
                head_tail_lines.pop(0)
            if s.startswith("SHM_CACHE "):
                parts = s.split()[1:]
                if len(parts) >= 5:
                    self.head_cache = {
                        "gpu_experts": int(parts[0]),
                        "ram_experts": int(parts[2]),
                        "ram_gib": round(int(parts[4]) / (1024**3), 2),
                    }
            if any(k in s for k in ("SHM_", "expert cache ", "resident RAM", "error", "Error", "no VRAM", "STRATA_")):
                print("[HEAD]", s, flush=True)
            if s.startswith("SHM_READY head "):
                head_ready = True
                break
        if not head_ready:
            print("[HEAD-LAST-LINES]\n" + "\n".join(head_tail_lines), flush=True)
            raise RuntimeError("Head worker exited before SHM_READY")
        if not self._tail_ready_ev.wait(120):
            raise RuntimeError("Tail worker did not reach SHM_READY within 120s")
        self.phase = "idle"
        print(
            f"[CLUSTER READY] cut={self.cut} latent=q{self.latent_fmt} kv={self.kv} ctx={self.context} "
            f"head_gpu={self.head_cache.get('gpu_experts')} tail_gpu={self.tail_cache.get('gpu_experts')} "
            f"eos={self.eos_ids}",
            flush=True,
        )

    def alive(self) -> bool:
        return (
            self.head_proc is not None and self.head_proc.poll() is None
            and self.tail_proc is not None and self.tail_proc.poll() is None
        )

    def generate(self, prompt_text: str, max_tokens: int, temperature: float, on_token=None, reasoning_budget: int = 0):
        prompt_ids = self.tok.encode(prompt_text, parse_special=True)
        if not prompt_ids:
            prompt_ids = [1]
        max_tokens = max(1, min(int(max_tokens), 16384))
        hold_str = ""
        if reasoning_budget and 0 < int(reasoning_budget) < max_tokens:
            hold_str = f"hold={int(reasoning_budget)}:{self.close_think_id} "

        with self.lock:
            if not self.alive():
                raise RuntimeError("Resident dual-PC cluster is not alive")
            t0 = time.perf_counter()
            self.phase = "prefilling"
            self.live_req = {
                "prompt_tokens": len(prompt_ids), "reused_tokens": 0,
                "max_tokens": max_tokens, "generated_tokens": 0,
                "ttft_ms": None, "decode_tok_s": None,
            }
            cmd = f"\t\tGEN {max_tokens} temperature=0 {hold_str}eos={self.eos_csv} " + ",".join(map(str, prompt_ids)) + "\n"
            self.head_proc.stdin.write(cmd)
            self.head_proc.stdin.flush()

            out_ids = []
            tok_times = []
            prev_text = ""
            spec_info = {}
            reused = 0
            gen_reason = "stop"
            try:
                while True:
                    line = self.head_proc.stdout.readline()
                    if not line:
                        break
                    s = line.rstrip()
                    if s.startswith("T ") and s[2:].isdigit():
                        now = time.perf_counter()
                        tid = int(s[2:])
                        if tid in self.eos_ids:
                            continue
                        out_ids.append(tid)
                        tok_times.append(now)
                        self.phase = "decoding"
                        ttft_cur = (tok_times[0] - t0) * 1000.0
                        span_cur = tok_times[-1] - tok_times[0]
                        self.live_req["generated_tokens"] = len(out_ids)
                        self.live_req["ttft_ms"] = round(ttft_cur, 1)
                        self.live_req["decode_tok_s"] = round((len(out_ids) - 1) / span_cur, 2) if span_cur > 0 else None
                        if on_token is not None:
                            full_text = self.tok.decode(out_ids)
                            delta = full_text[len(prev_text):]
                            prev_text = full_text
                            if delta:
                                on_token(delta)
                    elif s.startswith("SHM_REUSED "):
                        reused = int(s.split()[1])
                        self.live_req["reused_tokens"] = reused
                    elif s.startswith("SHM_PREFILL_PROGRESS "):
                        done_pf = int(s.split()[1])
                        self.live_req["prefill_processed"] = done_pf
                        print(f"[PREFILL] {done_pf}/{len(prompt_ids)} tokens", flush=True)
                    elif s.startswith("SHM_GENERATION "):
                        parts = s.split()
                        if len(parts) >= 5:
                            gen_reason = "length" if parts[4] == "length" else "stop"
                        print("[HEAD-GEN]", s, flush=True)
                    elif s.startswith("SHM_SPEC "):
                        p = s.split()[1:]
                        if len(p) >= 3:
                            spec_info = {"windows": int(p[0]), "proposed": int(p[1]), "accepted": int(p[2])}
                    elif s.startswith("SHM_DONE "):
                        break
                    elif not (s.startswith("  [") or s.startswith("BRANCH l=")):
                        print("[HEAD-GEN]", s, flush=True)
            finally:
                self.phase = "idle"

            full_text = self.tok.decode(out_ids)
            ttft_ms = (tok_times[0] - t0) * 1000.0 if tok_times else 0.0
            span = (tok_times[-1] - tok_times[0]) if len(tok_times) > 1 else 0.0
            decode_tps = ((len(out_ids) - 1) / span) if span > 0 else 0.0
            self.requests_served += 1
            self.last_metrics = {
                "time": time.strftime("%H:%M:%S"),
                "prompt_tokens": len(prompt_ids),
                "reused_tokens": reused,
                "completion_tokens": len(out_ids),
                "finish_reason": gen_reason,
                "ttft_ms": round(ttft_ms, 1),
                "decode_tok_s": round(decode_tps, 2),
                "spec": spec_info,
            }
            self.history.appendleft(dict(self.last_metrics))
            print(
                f"[REQ #{self.requests_served}] prompt={len(prompt_ids)} (reused={reused}) "
                f"out={len(out_ids)} ({gen_reason}) ttft={ttft_ms:.0f}ms decode={decode_tps:.2f} tok/s spec={spec_info}",
                flush=True,
            )
            return full_text, self.last_metrics

    def close(self):
        self._stop_telemetry = True
        for p in (self.head_proc, self.head_bridge, self.tail_proc):
            if p is not None and p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        subprocess.run(
            _ssh_base_args() + [f"{SSH_USER}@{TAIL_IP}",
             "taskkill /F /IM strata.exe /IM strata_bridge.exe 2>nul & exit /b 0"],
            check=False,
        )


STATUS_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Edge0-145B Dual-Host Live Monitor · Strata-Tunnel</title>
<style>
  :root { --bg:#0b0f17; --card:#131a27; --card2:#1a2335; --bd:#263248; --tx:#e6edf7; --mu:#8fa0bc; --ac:#38bdf8; --gn:#22c55e; --am:#f59e0b; --rd:#ef4444; }
  *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--tx);font-family:"Segoe UI",system-ui,sans-serif}
  .wrap{max-width:1120px;margin:0 auto;padding:20px}
  header{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:16px}
  h1{margin:0;font-size:20px;display:flex;align-items:center;gap:10px}
  .pill{font-size:12px;padding:3px 10px;border-radius:999px;border:1px solid var(--bd);background:var(--card2);font-weight:600}
  .pill.ok{color:var(--gn);border-color:rgba(34,197,94,.45);background:rgba(34,197,94,.12)}
  .pill.busy{color:var(--am);border-color:rgba(245,158,11,.45);background:rgba(245,158,11,.12)}
  .pill.err{color:var(--rd);border-color:rgba(239,68,68,.45);background:rgba(239,68,68,.12)}
  .grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-bottom:14px}
  @media(max-width:820px){.grid{grid-template-columns:1fr}}
  .card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:16px}
  .card h2{margin:0 0 10px 0;font-size:14.5px;color:var(--ac);display:flex;justify-content:space-between;align-items:center}
  .bar{height:9px;background:#0d1320;border:1px solid var(--bd);border-radius:5px;overflow:hidden;margin:6px 0 8px}
  .fill{height:100%;background:linear-gradient(90deg,#2563eb,#22d3ee);transition:width .3s}
  .fill.ram{background:linear-gradient(90deg,#7c3aed,#38bdf8)}
  .row{display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;font-size:13px;color:var(--mu)}
  .row b{color:var(--tx)}
  .kpi-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:14px}
  @media(max-width:820px){.kpi-grid{grid-template-columns:repeat(2,1fr)}}
  .kpi{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:12px}
  .kpi .k{font-size:12px;color:var(--mu)} .kpi .v{font-size:20px;font-weight:700;margin-top:4px;color:var(--tx)}
  table{width:100%;border-collapse:collapse;font-size:12.5px}
  th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--bd)}
  th{color:var(--mu);font-weight:600}
  .mono{font-family:Consolas,monospace}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>⚡ Edge0-145B 双机监控 <span id="phasePill" class="pill">连接中</span></h1>
    <div class="row"><span id="topo">-</span><span>•</span><span id="clock">-</span></div>
  </header>

  <div class="kpi-grid">
    <div class="kpi"><div class="k">实时生成速度</div><div class="v" id="kSpeed">-</div></div>
    <div class="kpi"><div class="k">首字延迟 (TTFT)</div><div class="v" id="kTtft">-</div></div>
    <div class="kpi"><div class="k">双机 GPU 热专家</div><div class="v" id="kExperts">-</div></div>
    <div class="kpi"><div class="k">已服务请求 / 上下文</div><div class="v" id="kReq">-</div></div>
  </div>

  <div class="grid">
    <div class="card">
      <h2><span id="headTitle">Head GPU</span><span id="headBadge" class="pill">-</span></h2>
      <div class="row"><span>VRAM</span><span id="headVram">-</span></div>
      <div class="bar"><div id="headVramBar" class="fill" style="width:0%"></div></div>
      <div class="row"><span>系统内存 (含专家锁页 + PLE 缓存)</span><span id="headRam">-</span></div>
      <div class="bar"><div id="headRamBar" class="fill ram" style="width:0%"></div></div>
      <div class="row" style="margin-top:8px"><span id="headCache">-</span><span id="headUtil">-</span></div>
    </div>
    <div class="card">
      <h2><span id="tailTitle">Tail GPU</span><span id="tailBadge" class="pill">-</span></h2>
      <div class="row"><span>VRAM</span><span id="tailVram">-</span></div>
      <div class="bar"><div id="tailVramBar" class="fill" style="width:0%"></div></div>
      <div class="row"><span>系统内存</span><span id="tailRam">-</span></div>
      <div class="bar"><div id="tailRamBar" class="fill ram" style="width:0%"></div></div>
      <div class="row" style="margin-top:8px"><span id="tailCache">-</span><span id="tailUtil">-</span></div>
    </div>
  </div>

  <div class="card">
    <h2><span>最近推理记录 (实时)</span><span id="liveBanner" class="mono" style="font-size:12px;color:var(--am)"></span></h2>
    <table>
      <thead><tr><th>时间</th><th>Prompt (复用)</th><th>输出</th><th>TTFT</th><th>Decode</th><th>MTP 接受率</th></tr></thead>
      <tbody id="histBody"><tr><td colspan="6" style="color:var(--mu)">暂无推理记录</td></tr></tbody>
    </table>
  </div>
</div>

<script>
function pct(a,b){ return b>0 ? Math.min(100, Math.round(a*100/b)) : 0; }
function renderNode(p, hw, cache, layerTxt){
  document.getElementById(p+'Title').textContent = (p==='head' ? 'Head · 5070 ' : 'Tail · 3060 ') + layerTxt;
  const b = document.getElementById(p+'Badge');
  if(!hw || !hw.online){ b.textContent='离线'; b.className='pill err'; return; }
  b.textContent = `${hw.temp_c}°C · GPU ${hw.gpu_util_pct}%`; b.className='pill ok';
  document.getElementById(p+'Vram').innerHTML = `<b>${hw.vram_used_mib}</b> / ${hw.vram_total_mib} MiB`;
  document.getElementById(p+'VramBar').style.width = pct(hw.vram_used_mib, hw.vram_total_mib) + '%';
  if(hw.ram_total_gib){
    document.getElementById(p+'Ram').innerHTML = `<b>${hw.ram_used_gib}</b> / ${hw.ram_total_gib} GiB`;
    document.getElementById(p+'RamBar').style.width = pct(hw.ram_used_gib, hw.ram_total_gib) + '%';
  }
  if(cache && cache.gpu_experts !== undefined){
    document.getElementById(p+'Cache').textContent = `热专家: GPU ${cache.gpu_experts}E · RAM ${cache.ram_experts}E (${cache.ram_gib} GiB)`;
  }
  document.getElementById(p+'Util').textContent = hw.name || '';
}
async function tick(){
  try{
    const r = await fetch('/api/status', {cache:'no-store'});
    const d = await r.json();
    const pp = document.getElementById('phasePill');
    const pmap = {idle:['在线 · 空闲','ok'], prefilling:['Prefill 中...','busy'], decoding:['推理吐字中...','busy'], loading:['加载中...','busy']};
    const [pt, pc] = d.alive ? (pmap[d.phase]||[d.phase,'ok']) : ['离线','err'];
    pp.textContent = pt; pp.className = 'pill ' + pc;
    document.getElementById('topo').textContent = `${d.model} · Cut ${d.cut}/${48-d.cut} · ${d.latent.toUpperCase()} Dense · ${d.kv} KV · PLE=${d.head_ple_io}`;
    document.getElementById('clock').textContent = new Date().toLocaleTimeString();

    const active = (d.phase === 'prefilling' || d.phase === 'decoding') ? d.live_request : d.last_request;
    document.getElementById('kSpeed').textContent = (active && active.decode_tok_s) ? `${active.decode_tok_s} tok/s` : '-';
    document.getElementById('kTtft').textContent = (active && active.ttft_ms != null) ? `${active.ttft_ms} ms` : '-';
    const totE = (d.head.gpu_experts||0) + (d.tail.gpu_experts||0);
    document.getElementById('kExperts').textContent = totE ? `${totE} E` : '-';
    document.getElementById('kReq').textContent = `${d.requests_served} / ${Math.round(d.context/1024)}K`;

    renderNode('head', d.hw && d.hw.head, d.head, `(层 0..${d.cut-1})`);
    renderNode('tail', d.hw && d.hw.tail, d.tail, `(层 ${d.cut}..47)`);

    const lb = document.getElementById('liveBanner');
    if(d.phase === 'prefilling' || d.phase === 'decoding'){
      const lr = d.live_request || {};
      const pf = d.phase === 'prefilling' ? ` prefill=${lr.prefill_processed||0}/${lr.prompt_tokens||0}` : '';
      lb.textContent = `[LIVE ${d.phase.toUpperCase()}]${pf} prompt=${lr.prompt_tokens||0} (reused=${lr.reused_tokens||0}) gen=${lr.generated_tokens||0}/${lr.max_tokens||0} ${lr.decode_tok_s ? lr.decode_tok_s+' tok/s' : ''}`;
    } else { lb.textContent = ''; }

    const tb = document.getElementById('histBody');
    if(d.history && d.history.length){
      tb.innerHTML = d.history.map(x => {
        const sp = x.spec && x.spec.proposed ? `${x.spec.accepted}/${x.spec.proposed} (${Math.round(100*x.spec.accepted/x.spec.proposed)}%)` : '-';
        return `<tr class="mono"><td>${x.time||'-'}</td><td>${x.prompt_tokens} (${x.reused_tokens})</td><td>${x.completion_tokens}</td><td>${x.ttft_ms} ms</td><td><b>${x.decode_tok_s} tok/s</b></td><td>${sp}</td></tr>`;
      }).join('');
    }
  }catch(e){
    const pp = document.getElementById('phasePill');
    pp.textContent = '连接中断'; pp.className = 'pill err';
  }
}
tick(); setInterval(tick, 1500);
</script>
</body>
</html>
"""


def make_handler(cluster: ResidentEdge0Cluster, listen_port: int = 8081):
    fp_src = f"{MODEL_ID}:cut={cluster.cut}:q{cluster.latent_fmt}:{cluster.kv}:{cluster.context}".encode("utf-8")
    fingerprint = hashlib.sha256(fp_src).hexdigest()

    class OpenAIHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                self.close_connection = True

        def _send_cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

        def _send_json(self, code: int, payload: dict):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self._send_cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def do_OPTIONS(self):
            self.send_response(204)
            self._send_cors()
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

        def _send_html(self, code: int, html: str):
            body = html.encode("utf-8")
            self.send_response(code)
            self._send_cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/status"):
                self._send_html(200, STATUS_HTML)
            elif path == "/api/status":
                self._send_json(200, {
                    "alive": cluster.alive(),
                    "phase": cluster.phase,
                    "model": MODEL_ID,
                    "cut": cluster.cut,
                    "latent": f"q{cluster.latent_fmt}",
                    "kv": cluster.kv,
                    "context": cluster.context,
                    "head_ple_io": cluster.head_ple_io,
                    "head": cluster.head_cache,
                    "tail": cluster.tail_cache,
                    "hw": cluster.hw_telemetry,
                    "requests_served": cluster.requests_served,
                    "live_request": cluster.live_req,
                    "last_request": cluster.last_metrics,
                    "history": list(cluster.history),
                })
            elif path == "/health":
                self._send_json(200 if cluster.alive() else 503, {
                    "status": "ok" if cluster.alive() else "down",
                    "model": MODEL_ID,
                    "topology": f"5070+3060 5GbE cut={cluster.cut}/48",
                    "latent": f"q{cluster.latent_fmt}",
                    "kv": cluster.kv,
                    "context": cluster.context,
                    "head": cluster.head_cache,
                    "tail": cluster.tail_cache,
                    "requests_served": cluster.requests_served,
                    "last_request": cluster.last_metrics,
                })
            elif path == "/capabilities":
                max_out = min(8192, max(1024, cluster.context - 4096 - 1))
                self._send_json(200 if cluster.alive() else 503, {
                    "schema_version": 1,
                    "service": "strata",
                    "ready": cluster.alive(),
                    "family": "edge0",
                    "api_base_url": f"http://{_detect_lan_ip()}:{listen_port}/v1",
                    "model": MODEL_ID,
                    "fingerprint": fingerprint,
                    "input_modalities": ["text"],
                    "tool_calling": True,
                    "context_tokens": cluster.context,
                    "generation_defaults": {
                        "max_tokens": max_out,
                        "reasoning_budget_tokens": min(4096, max_out // 2),
                        "reasoning_effort": "medium",
                    },
                    "pi_recommendation": {
                        "compaction": {
                            "keepRecentTokens": min(20000, cluster.context // 4),
                        }
                    },
                })
            elif path in ("/v1/models", "/models"):
                self._send_json(200, {
                    "object": "list",
                    "data": [{
                        "id": MODEL_ID,
                        "object": "model",
                        "created": int(time.time()),
                        "owned_by": "strata-tunnel-dual",
                        "context_window": cluster.context,
                        "limit": {"context": cluster.context, "output": 16384},
                    }],
                })
            else:
                self._send_json(404, {"error": {"message": f"Not found: {self.path}"}})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                req = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                self._send_json(400, {"error": {"message": f"Invalid JSON: {exc}"}})
                return

            if self.path not in ("/v1/chat/completions", "/v1/completions", "/chat/completions", "/completions"):
                self._send_json(404, {"error": {"message": f"Unsupported path: {self.path}"}})
                return

            is_chat = "chat" in self.path
            stream = bool(req.get("stream", False))
            max_tokens = req.get("max_tokens") or req.get("max_completion_tokens") or 2048
            temperature = req.get("temperature", 0.0)
            ctk = req.get("chat_template_kwargs") or {}
            enable_thinking = req.get("enable_thinking", ctk.get("enable_thinking", True))
            reasoning_budget = int(req.get("reasoning_budget_tokens") or 0)
            tools = req.get("tools")
            req_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
            created = int(time.time())

            if is_chat:
                prompt_text = format_chat_prompt(req.get("messages", []), enable_thinking=bool(enable_thinking), tools=tools)
            else:
                prompt_text = str(req.get("prompt", ""))

            try:
                if stream:
                    self.send_response(200)
                    self._send_cors()
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    state = {"in_think": bool(is_chat and enable_thinking), "buf": "", "content_buf": "", "in_tc": False}

                    def emit_chunk(delta_obj):
                        chunk = {
                            "id": req_id,
                            "object": "chat.completion.chunk" if is_chat else "text_completion",
                            "created": created, "model": MODEL_ID,
                            "choices": [{"index": 0, "delta" if is_chat else "text": delta_obj, "finish_reason": None}],
                        }
                        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()

                    def on_delta(delta: str):
                        if not is_chat:
                            emit_chunk(delta)
                            return
                        state["buf"] += delta
                        while state["buf"]:
                            if state["in_think"]:
                                idx = state["buf"].find("</think>")
                                if idx >= 0:
                                    r_part = state["buf"][:idx]
                                    if r_part:
                                        emit_chunk({"reasoning_content": r_part})
                                    state["buf"] = state["buf"][idx + len("</think>"):].lstrip("\n")
                                    state["in_think"] = False
                                    continue
                                if len(state["buf"]) > 10:
                                    emit_chunk({"reasoning_content": state["buf"][:-10]})
                                    state["buf"] = state["buf"][-10:]
                                break
                            else:
                                if tools and ("<tool_call>" in state["buf"] or state["in_tc"]):
                                    state["in_tc"] = True
                                    state["content_buf"] += state["buf"]
                                    state["buf"] = ""
                                    break
                                if tools and len(state["buf"]) < 12 and "<" in state["buf"]:
                                    break
                                emit_chunk({"content": state["buf"]})
                                state["content_buf"] += state["buf"]
                                state["buf"] = ""
                                break

                    full_text, metrics = cluster.generate(
                        prompt_text, max_tokens, temperature, on_token=on_delta, reasoning_budget=reasoning_budget
                    )
                    if is_chat and state["buf"]:
                        if state["in_think"]:
                            emit_chunk({"reasoning_content": state["buf"]})
                        elif not state["in_tc"]:
                            emit_chunk({"content": state["buf"]})
                            state["content_buf"] += state["buf"]
                        else:
                            state["content_buf"] += state["buf"]

                    finish_reason = metrics.get("finish_reason", "stop")
                    if is_chat and tools and "<tool_call>" in state["content_buf"]:
                        _, parsed_calls = extract_tool_calls(state["content_buf"])
                        if parsed_calls:
                            finish_reason = "tool_calls"
                            for idx_tc, tc in enumerate(parsed_calls):
                                emit_chunk({"tool_calls": [{"index": idx_tc, **tc}]})

                    end_chunk = {
                        "id": req_id,
                        "object": "chat.completion.chunk" if is_chat else "text_completion",
                        "created": created, "model": MODEL_ID,
                        "choices": [{"index": 0, "delta" if is_chat else "text": {} if is_chat else "", "finish_reason": finish_reason}],
                        "usage": {
                            "prompt_tokens": metrics["prompt_tokens"],
                            "completion_tokens": metrics["completion_tokens"],
                            "total_tokens": metrics["prompt_tokens"] + metrics["completion_tokens"],
                        },
                        "timings": metrics,
                    }
                    self.wfile.write(f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    self.close_connection = True
                else:
                    text, metrics = cluster.generate(
                        prompt_text, max_tokens, temperature, reasoning_budget=reasoning_budget
                    )
                    usage = {
                        "prompt_tokens": metrics["prompt_tokens"],
                        "completion_tokens": metrics["completion_tokens"],
                        "total_tokens": metrics["prompt_tokens"] + metrics["completion_tokens"],
                    }
                    finish_reason = metrics.get("finish_reason", "stop")
                    if is_chat:
                        reasoning_txt = None
                        content_txt = text
                        if enable_thinking and "</think>" in text:
                            r_part, c_part = text.split("</think>", 1)
                            reasoning_txt = r_part.replace("<think>", "").strip()
                            content_txt = c_part.lstrip("\n")
                        msg_obj = {"role": "assistant", "content": content_txt}
                        if reasoning_txt:
                            msg_obj["reasoning_content"] = reasoning_txt
                        if tools and "<tool_call>" in content_txt:
                            cleaned, parsed_calls = extract_tool_calls(content_txt)
                            if parsed_calls:
                                msg_obj["content"] = cleaned or None
                                msg_obj["tool_calls"] = parsed_calls
                                finish_reason = "tool_calls"
                        payload = {
                            "id": req_id, "object": "chat.completion",
                            "created": created, "model": MODEL_ID,
                            "choices": [{
                                "index": 0,
                                "message": msg_obj,
                                "finish_reason": finish_reason,
                            }],
                            "usage": usage,
                            "timings": metrics,
                        }
                    else:
                        payload = {
                            "id": req_id, "object": "text_completion",
                            "created": created, "model": MODEL_ID,
                            "choices": [{"index": 0, "text": text, "finish_reason": finish_reason}],
                            "usage": usage,
                            "timings": metrics,
                        }
                    self._send_json(200, payload)
            except Exception as exc:
                if not stream:
                    self._send_json(500, {"error": {"message": str(exc)}})

    return OpenAIHandler


def main():
    ap = argparse.ArgumentParser(description="Strata-Tunnel v0.5.1 Edge0-145B dual-host OpenAI API + live /status monitor")
    ap.add_argument("--config", default="", help="Path to edge0.json config (default: .local/edge0.json if present)")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--cut", type=int, default=24)
    ap.add_argument("--latent", choices=["8", "4"], default="8")
    ap.add_argument("--context", type=int, default=65536)
    ap.add_argument("--kv", default="int8")
    ap.add_argument("--vram-reserve", type=int, default=500)
    ap.add_argument("--head-vram-reserve", type=int, default=None)
    ap.add_argument("--tail-vram-reserve", type=int, default=None)
    ap.add_argument("--head-ram-gib", type=int, default=46)
    ap.add_argument("--tail-ram-gib", type=int, default=18)
    ap.add_argument("--spec", type=int, default=4)
    ap.add_argument("--spec-min-p", type=float, default=0.5)
    ap.add_argument("--head-ple-io", choices=["direct", "mmap", "ram"], default="mmap")
    ap.add_argument("--tail-ple-io", choices=["direct", "mmap"], default="direct")
    ap.add_argument("--head-pin-gib", type=float, default=28.0)
    ap.add_argument("--tail-pin-gib", type=float, default=10.0)
    ap.add_argument("--log-file", default="")
    args = ap.parse_args()

    apply_runtime_config(args.config)

    if args.log_file:
        lp = Path(args.log_file)
        lp.parent.mkdir(parents=True, exist_ok=True)
        lf = lp.open("w", encoding="utf-8", buffering=1)
        sys.stdout = lf
        sys.stderr = lf

    head_res = args.head_vram_reserve if args.head_vram_reserve is not None else args.vram_reserve
    tail_res = args.tail_vram_reserve if args.tail_vram_reserve is not None else args.vram_reserve
    cluster = ResidentEdge0Cluster(
        args.cut, args.latent, args.context, args.kv,
        head_res, tail_res, args.head_ram_gib, args.tail_ram_gib,
        args.spec, args.spec_min_p,
        args.head_ple_io, args.tail_ple_io,
        args.head_pin_gib, args.tail_pin_gib,
    )

    def handle_sig(signum, frame):
        print("\nShutting down resident Edge0 dual-PC server...", flush=True)
        cluster.close()
        os._exit(0)

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    try:
        cluster.start()
        httpd = ThreadingHTTPServer((args.host, args.port), make_handler(cluster, args.port))
        lan_ip = _detect_lan_ip()
        print(f"OpenAI API READY : http://127.0.0.1:{args.port}/v1 (LAN: http://{lan_ip}:{args.port}/v1)", flush=True)
        print(f"Live Monitor UI  : http://127.0.0.1:{args.port}/status (LAN: http://{lan_ip}:{args.port}/status)", flush=True)
        httpd.serve_forever()
    finally:
        cluster.close()


if __name__ == "__main__":
    main()
