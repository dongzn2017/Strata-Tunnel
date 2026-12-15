"""Read-only browser dashboard for Strata Tunnel nodes."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
import runpy
import socket
import subprocess
import sys
import threading
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener


STAGE_FIELDS = (
    'run_id', 'role', 'layer_range', 'model', 'phase', 'updated_at', 'prompt_tokens', 'prompt_tokens_processed', 'context_tokens',
    'requested_tokens', 'generated_tokens', 'reasoning_budget_tokens', 'reused',
    'draft', 'ttft_ms', 'decode_tokens_s', 'expert_gpu_slots', 'expert_ram_slots', 'expert_ram_bytes',
    'expert_file_bytes', 'forward_payload_bytes', 'reverse_payload_bytes',
    'draft_windows', 'drafts_proposed', 'drafts_accepted', 'tokens_per_window', 'ms_per_window',
    'hit_rate', 'pcie_share', 'ram_blobs', 'file_blobs', 'file_mb',
    'peer_wait_ms', 'avg_unique_experts_per_layer',
    'adapt_rounds', 'adapt_swaps', 'adapt_ms', 'adapt_blocked_ms',
    'worker_pid', 'requests_served',
    'prefill_tokens', 'prefill_tokens_processed', 'prefill_ms', 'prefill_tokens_s', 'experts_on_ssd',
)
SAMPLE_SECONDS = 2
MAX_NODE_BYTES = 64 * 1024


class MemoryStatus(ctypes.Structure):
    _fields_ = [('length', wintypes.DWORD), ('load', wintypes.DWORD)] + [
        (key, ctypes.c_uint64) for key in ('total', 'available', 'page_total', 'page_available',
                                          'virtual_total', 'virtual_available', 'virtual_extended')
    ]


def host_memory():
    if os.name != 'nt':
        try:
            info = {}
            for line in Path('/proc/meminfo').read_text(encoding='utf-8').splitlines():
                key, _, rest = line.partition(':')
                parts = rest.strip().split()
                if parts and parts[0].isdigit():
                    info[key] = int(parts[0]) * 1024
            total = info.get('MemTotal')
            avail = info.get('MemAvailable', info.get('MemFree'))
            if total and avail is not None:
                return {'total_bytes': total, 'used_bytes': total - avail}
        except OSError:
            pass
        return None
    memory = MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
        return None
    return {'total_bytes': memory.total, 'used_bytes': memory.total - memory.available}


def gpu_sample(index):
    try:
        result = subprocess.run(
            ['nvidia-smi', '-i', str(index),
             '--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu',
             '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=2, check=True,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        return parse_gpu(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, StopIteration):
        return None


def parse_gpu(csv_text):
    name, load, used, total, temperature = next(csv.reader(csv_text.splitlines(), skipinitialspace=True))
    try:
        degrees = int(float(temperature))
    except (ValueError, OverflowError):
        degrees = None
    return {'name': name, 'load_pct': int(load), 'used_mib': int(used), 'total_mib': int(total),
            'temperature_c': degrees}


def stages_in(directory):
    stages = []
    for role in ('head', 'tail'):
        try:
            with (directory / f'{role}.json').open(encoding='utf-8-sig') as file:
                data = json.loads(file.read(MAX_NODE_BYTES))
            if isinstance(data, dict) and data.get('role') == role:
                stages.append({field: data[field] for field in STAGE_FIELDS if field in data})
        except (OSError, ValueError):
            continue
    return stages


HY4_EXPERTS = re.compile(r'experts 4-tier: (\d+) static VRAM .*?, (\d+) in .*? \(([\d.]+) GB\), (\d+) on SSD')


class Hy4Stages:
    """Use Strata's live counters and each Hy4 worker's own residency report."""

    def __init__(self, directory, port, tail_log=None):
        self.directory = directory
        profile = json.loads((directory / 'profile.json').read_text(encoding='utf-8'))
        args = profile['args']
        self.model = profile['model_name']
        self.engine_model = Path(args[args.index('--native') + 1]).name
        self.cut = int(args[args.index('--tunnel-cut') + 1])
        self.context = int(args[args.index('--max-context') + 1])
        self.drafter = profile.get('drafting', 'off')
        self.tail_log = tail_log
        self.url = f'http://127.0.0.1:{port}/metrics'
        self.http = build_opener(ProxyHandler({}))
        self.logs = {}
        self.data = {}
        threading.Thread(target=self.poll, name='monitor-hy4', daemon=True).start()

    def residency(self, role, path):
        previous, offset, stats = self.logs.get(role, (None, 0, {}))
        if path != previous:
            offset, stats = 0, {}
        if path is not None:
            try:
                with path.open('rb') as file:
                    file.seek(offset)
                    for line in file.read(MAX_NODE_BYTES).splitlines(keepends=True):
                        if not line.endswith(b'\n'):
                            break
                        offset += len(line)
                        text = line.decode('utf-8', errors='replace')
                        if 'engine started:' in text:
                            stats = {}
                        match = HY4_EXPERTS.search(text)
                        if match:
                            gpu, ram, gb, ssd = match.groups()
                            stats = {'expert_gpu_slots': int(gpu), 'expert_ram_slots': int(ram),
                                     'expert_ram_bytes': round(float(gb) * 10**9), 'experts_on_ssd': int(ssd)}
            except OSError:
                pass
        self.logs[role] = (path, offset, stats)
        return stats

    def snapshot(self):
        data = {}
        try:
            with self.http.open(self.url, timeout=1) as response:
                data = json.loads(response.read(1024 * 1024))
            engine = data.get('engine', {})
            if engine.get('arch') != 'hy4flash' or engine.get('model') != self.engine_model:
                data = {}
        except (OSError, ValueError):
            pass
        live = data.get('live', {})
        state = live.get('state')
        live_phase = {'reading': 'prefilling', 'generating': 'decoding', 'idle': 'ready', 'unloaded': 'unloaded'}
        phase = live_phase.get(state, 'starting')
        base = {'run_id': self.directory.name, 'model': self.model, 'context_tokens': self.context,
                'updated_at': time.time(), 'draft': 'off'}
        head = {**base, 'role': 'head', 'layer_range': [0, self.cut], 'phase': phase, 'draft': self.drafter}
        tail = {**base, 'role': 'tail', 'layer_range': [self.cut, 42],
                'phase': 'running' if phase in ('prefilling', 'decoding') else phase}
        logs = (p for p in self.directory.glob('tail-*.log') if p.stem[5:].isdigit())
        tail_log = self.tail_log or max(logs, key=lambda p: int(p.stem[5:]), default=None)
        for stage, path in ((head, self.directory / 'head.log'), (tail, tail_log)):
            residency = self.residency(stage['role'], path)
            if state != 'unloaded':
                stage.update(residency)
        if phase in ('prefilling', 'decoding'):
            total = live.get('prompt_total') or live.get('prompt_tokens') or 0
            reused = min(total, live.get('reused') or 0)
            seen = live.get('prompt_read') or (total if phase == 'decoding' else reused)
            head.update(prompt_tokens=total, reused=reused, prefill_tokens=total - reused,
                        prefill_tokens_processed=max(0, min(seen, total) - reused),
                        prefill_tokens_s=live.get('prefill_tok_s_mean'), requested_tokens=live.get('max_tokens'),
                        generated_tokens=live.get('generated') or 0, decode_tokens_s=live.get('tok_s_mean'))
        elif state == 'idle' and data.get('requests'):
            last = data['requests'][0]
            if last.get('gen') == data['engine'].get('gen'):
                total = last.get('prompt_total') or last.get('prompt_tokens') or 0
                reused = min(total, last.get('reused') or 0)
                read = max(0, min(last.get('prompt_tokens') or total, total) - reused)
                ms, ttft = last.get('prompt_ms'), last.get('first_engine_token_s')
                head.update(prompt_tokens=total, reused=reused, prefill_tokens=total - reused,
                            prefill_tokens_processed=read, prefill_ms=ms,
                            prefill_tokens_s=read * 1000 / ms if ms else None,
                            generated_tokens=last.get('output_tokens'), decode_tokens_s=last.get('decode_tok_s'),
                            ttft_ms=ttft * 1000 if ttft is not None else None,
                            requests_served=data.get('totals', {}).get('requests'))
        return {'head': head, 'tail': tail}

    def poll(self):
        while True:
            self.data = self.snapshot()
            time.sleep(1)


class Node:
    def __init__(self, options):
        self.name = options.name
        self.index = options.gpu
        self.state_dir = options.state_dir
        self.sample = {'gpu': None, 'ram': None, 'sampled_at': None}
        threading.Thread(target=self.poll, name='monitor-sample', daemon=True).start()

    def poll(self):
        while True:
            self.sample = {'gpu': gpu_sample(self.index), 'ram': host_memory(), 'sampled_at': time.time()}
            time.sleep(SAMPLE_SECONDS)

    def snapshot(self):
        return {'name': self.name, 'online': True, **self.sample, 'stages': stages_in(self.state_dir)}


class SshNode:
    """Sample the registered worker once for all dashboard viewers."""

    SAMPLE = """
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $gpu = nvidia-smi -i 0 --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits
    $os = Get-CimInstance Win32_OperatingSystem
    $statePath = Join-Path $env:LOCALAPPDATA 'StrataTunnel/monitor/tail.json'
    $state = $null
    if (Test-Path -LiteralPath $statePath) {
        try { $state = Get-Content -Raw -LiteralPath $statePath | ConvertFrom-Json } catch {}
    }
    @{ gpu = ($gpu | Select-Object -First 1); total = $os.TotalVisibleMemorySize;
       free = $os.FreePhysicalMemory; stage = $state } | ConvertTo-Json -Depth 6 -Compress
    """

    SAMPLE_LINUX = """python3 -c '
import json, pathlib, subprocess
gpu = ""
try:
    r = subprocess.run(["nvidia-smi", "-i", "0", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
    if r.returncode == 0 and r.stdout.strip():
        gpu = r.stdout.strip().splitlines()[0]
except Exception:
    pass
mem = {}
for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
    parts = line.split()
    if len(parts) >= 2:
        mem[parts[0].rstrip(":")] = int(parts[1])
total = mem.get("MemTotal", 0)
free = mem.get("MemAvailable", mem.get("MemFree", 0))
stage = None
p = pathlib.Path.home() / "StrataTunnel" / "monitor" / "tail.json"
if p.is_file():
    try:
        stage = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pass
print(json.dumps({"gpu": gpu, "total": total, "free": free, "stage": stage}, separators=(",", ":")))
'"""

    def __init__(self, name, connection, platform=None):
        self.name = name
        self.connection = json.loads(connection.read_text(encoding='utf-8-sig'))
        self.platform = (platform or self.connection.get('platform') or 'windows').strip().lower()
        tc = runpy.run_path(str(Path(__file__).with_name('tunnel_config.py')))
        self.remote_exec = tc['remote_exec']
        self.sample = self.offline()
        threading.Thread(target=self.poll, name='monitor-ssh-sample', daemon=True).start()

    def offline(self):
        return {'name': self.name, 'online': False, 'gpu': None, 'ram': None, 'stages': [], 'sampled_at': None}

    def poll(self):
        while True:
            try:
                script = self.SAMPLE_LINUX if self.platform == 'linux' else self.SAMPLE
                raw = self.remote_exec(self.connection, script, host_platform=self.platform, timeout=10)
                data = json.loads(raw)
                total, free = int(data['total']), int(data['free'])
                stage = data.get('stage')
                stages = []
                if isinstance(stage, dict) and stage.get('role') == 'tail':
                    stages.append({key: stage[key] for key in STAGE_FIELDS if key in stage})
                self.sample = {'name': self.name, 'online': True, 'sampled_at': time.time(),
                               'gpu': parse_gpu(data['gpu']), 'ram': {'total_bytes': total * 1024,
                                                                    'used_bytes': (total - free) * 1024},
                               'stages': stages}
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, StopIteration, subprocess.SubprocessError):
                self.sample = self.offline()
            time.sleep(SAMPLE_SECONDS * 2)

    def snapshot(self):
        return self.sample


def fetch_peer(peer):
    name, origin = peer
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(f'{origin}/api/node', timeout=2) as response:
            data = json.loads(response.read(MAX_NODE_BYTES))
        if not isinstance(data, dict) or 'stages' not in data:
            raise ValueError('Invalid node response')
        return {**data, 'name': name, 'online': True}
    except (OSError, URLError, ValueError):
        return {'name': name, 'online': False, 'gpu': None, 'ram': None, 'stages': []}


def request_handler(node, peers, allowed, html, ssh_peer=None, stage_source=None):
    def snapshot(source, role):
        data = source.snapshot()
        if stage_source is not None:
            stage = stage_source.data.get(role)
            return {**data, 'stages': [stage] if stage and data['online'] else []}
        return data

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send_body(self, content_type, body):
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, data):
            self.send_body('application/json; charset=utf-8', json.dumps(data).encode('utf-8'))

        def do_GET(self):
            source = IPv4Address(self.client_address[0])
            if not source.is_loopback and not any(source in network for network in allowed):
                self.send_error(403)
                return
            if self.path == '/':
                self.send_body('text/html; charset=utf-8', html)
            elif self.path == '/api/node' and node is not None:
                self.send_json(snapshot(node, 'head'))
            elif self.path == '/api/cluster':
                nodes = [snapshot(node, 'head')] if node is not None else []
                if ssh_peer is not None:
                    nodes.append(snapshot(ssh_peer, 'tail'))
                if peers:
                    with ThreadPoolExecutor(max_workers=len(peers)) as pool:
                        nodes.extend(pool.map(fetch_peer, peers))
                self.send_json({'nodes': nodes})
            else:
                self.send_error(404)

    return Handler


def ipv4(text):
    try:
        return IPv4Address(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError('Expected a numeric IPv4 address') from error


def client_network(text):
    try:
        return IPv4Network(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError('Expected an IPv4 address or network') from error


def peer_address(text):
    name, separator, origin = text.partition('=')
    url = urlsplit(origin)
    if (not name or not separator or url.scheme != 'http' or
            not url.hostname or url.username or url.password or url.path not in ('', '/') or url.query or url.fragment):
        raise argparse.ArgumentTypeError('Expected NAME=http://IP:PORT')
    ipv4(url.hostname)
    try:
        if not url.port:
            raise ValueError
    except ValueError as error:
        raise argparse.ArgumentTypeError('The peer URL needs a valid port') from error
    return name, origin.rstrip('/')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--name', default=socket.gethostname())
    parser.add_argument('--bind', type=ipv4, default=IPv4Address('127.0.0.1'))
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--allow-client', action='append', type=client_network, default=[])
    parser.add_argument('--peer', action='append', type=peer_address, default=[], metavar='NAME=http://IP:PORT')
    parser.add_argument('--ssh-peer-name', default='Tail')
    parser.add_argument('--ssh-connection', type=Path, help='registered worker connection for live telemetry')
    parser.add_argument('--stop-with-stdin', action='store_true', help='stop when the parent closes standard input')
    parser.add_argument('--viewer-only', action='store_true', help='show only the configured peer nodes')
    parser.add_argument('--gpu', type=int, default=0)
    parser.add_argument('--hy4-dir', type=Path, help='Hy4 run directory with the profile and worker logs')
    parser.add_argument('--hy4-api-port', type=int, default=8097)
    parser.add_argument('--hy4-tail-log', type=Path, help='optional accessible tail log from a manual Hy4 worker')
    parser.add_argument('--state-dir', type=Path,
                        default=Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'StrataTunnel/monitor')
    options = parser.parse_args()
    if not 0 <= options.port <= 65535 or options.gpu < 0:
        parser.error('Invalid port or GPU index')
    if not options.bind.is_loopback and not options.allow_client:
        parser.error('A LAN bind requires at least one --allow-client address')
    if options.viewer_only and not (options.peer or options.ssh_connection):
        parser.error('--viewer-only requires --peer or --ssh-connection')

    html = Path(__file__).with_name('monitor-dashboard.html').read_bytes()
    ssh_peer = SshNode(options.ssh_peer_name, options.ssh_connection) if options.ssh_connection else None
    stages = Hy4Stages(options.hy4_dir, options.hy4_api_port, options.hy4_tail_log) if options.hy4_dir else None
    handler = request_handler(None if options.viewer_only else Node(options), options.peer,
                              set(options.allow_client), html, ssh_peer, stages)
    with ThreadingHTTPServer((str(options.bind), options.port), handler) as server:
        if options.stop_with_stdin:
            def stop_at_eof():
                sys.stdin.read()
                server.shutdown()

            threading.Thread(target=stop_at_eof, name='monitor-parent', daemon=True).start()
        print(f'MONITOR http://{options.bind}:{server.server_port}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
