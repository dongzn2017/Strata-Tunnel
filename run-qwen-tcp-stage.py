"""Run one real Qwen layer worker and its local TCP bridge endpoint."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import socket
import struct
import subprocess
import threading
import time


ROW_BYTES = 51216
PREFILL_ROW_BYTES = 40964
MAX_PREFILL_BATCH = 2048
DEFAULT_CUT = 24
LAYERS = 48
EXPERTS_PER_LAYER = 512
PROJECT = Path(__file__).resolve().parent
IQ3_REFERENCE = PROJECT / 'references/iq3-xxs-v31-greedy.json'


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def read_expert_profile(path, *, layers=LAYERS, experts_per_layer=EXPERTS_PER_LAYER, expected_sha256=None):
    data = path.read_bytes()
    if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError(f'Expert profile differs from the pinned ranking: {path}')
    if len(data) < 24:
        raise ValueError(f'Incomplete expert profile: {path}')
    magic, version, p_layers, p_experts, slots, count = struct.unpack_from('<4s5I', data)
    ranked_end = 24 + 4 * count
    if ((magic, version, p_layers, p_experts) != (b'STRP', 1, layers, experts_per_layer)
            or not 0 < count <= slots or len(data) not in (ranked_end, ranked_end + 4 * p_layers * p_experts)):
        raise ValueError(f'Invalid expert profile header: {path}')
    pairs = list(struct.iter_unpack('<HH', data[24:ranked_end]))
    if len(set(pairs)) != count or any(layer >= layers or expert >= experts_per_layer for layer, expert in pairs):
        raise ValueError(f'Duplicate or out-of-range pair in expert profile: {path}')
    return pairs


class StageStatus:
    """Publish the latest stage state without giving the monitor process control."""

    def __init__(self, options, layer_range):
        self.path = options.monitor_state_dir / f'{options.role}.json'
        self.data = {'run_id': options.run_id, 'role': options.role, 'layer_range': layer_range,
                     'model': options.model_root.name, 'requested_tokens': None, 'generated_tokens': 0,
                     'draft': options.drafter if options.spec_width > 1 else 'off'}
        self.last_write = 0.0

    def update(self, phase=None, **data):
        self.data.update(data)
        if phase is not None:
            self.data['phase'] = phase
        now = time.monotonic()
        if phase is None and now - self.last_write < 0.5:
            return
        self.last_write = now
        self.data['updated_at'] = time.time()
        temporary = self.path.with_name(f'{self.path.name}.{os.getpid()}.tmp')
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(self.data) + '\n', encoding='utf-8')
            temporary.replace(self.path)
        except OSError:
            # Telemetry is optional. A locked or unavailable state directory must not interrupt inference.
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


class Child:
    def __init__(self, argv, log_path, env=None, stdin=False, history_limit=None):
        self.events = queue.Queue()
        self.lines = []
        self.history_limit = history_limit
        self.process = subprocess.Popen(
            argv, env=env, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding='utf-8', errors='replace', bufsize=1,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        self.reader = threading.Thread(target=self.read_lines, args=(log_path,), daemon=True)
        self.reader.start()

    def read_lines(self, log_path):
        try:
            with log_path.open('w', encoding='utf-8', buffering=1) as log:
                for raw in self.process.stdout:
                    received_at = time.perf_counter()
                    log.write(raw)
                    line = raw.rstrip()
                    self.lines.append(line)
                    if self.history_limit and len(self.lines) > self.history_limit:
                        del self.lines[:-self.history_limit]
                    self.events.put((received_at, line))
        finally:
            self.events.put((time.perf_counter(), None))

    def next_line(self, deadline, bridge=None):
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise RuntimeError(f'Process {self.process.pid} timed out. Last output: {self.lines[-4:]}')
            if bridge and bridge.process.poll() not in (None, 0):
                raise RuntimeError(f'Bridge exited during inference: {bridge.lines[-4:]}')
            try:
                received_at, line = self.events.get(timeout=min(remaining, 1) if bridge else remaining)
                break
            except queue.Empty:
                continue
        if line is None:
            raise RuntimeError(f'Process {self.process.pid} exited before its marker. Last output: {self.lines[-4:]}')
        return received_at, line

    def expect(self, pattern, timeout, bridge=None):
        deadline = time.perf_counter() + timeout
        while True:
            _, line = self.next_line(deadline, bridge)
            if re.fullmatch(pattern, line):
                return line

    def wait(self, timeout):
        code = self.process.wait(timeout=timeout)
        self.reader.join(timeout=5)
        if code:
            raise RuntimeError(f'Process {self.process.pid} exited {code}. Last output: {self.lines[-4:]}')

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)
        self.reader.join(timeout=5)


def worker_args(options, reference):
    root = options.model_root
    receipt_path = root / 'pack-receipt.json'
    if receipt_path.is_file():
        receipt = read_json(receipt_path)
        expected_rev = reference.get('model_revision')
        if expected_rev and receipt.get('revision') and receipt['revision'] != expected_rev:
            raise RuntimeError('Model revision differs from the reference')
        for shard in receipt.get('shards', []):
            path = root / 'gguf' / Path(shard['name']).name
            if not path.is_file() or (shard.get('size') and path.stat().st_size != shard['size']):
                raise RuntimeError(f'Missing model shard or incorrect size: {path}')

    values = {
        '--pack': root / 'pack',
        '--expert-profile': options.profile,
        '--resident-budget-gib': str(options.resident_gib),
        '--expert-cache': str(options.expert_slots),
        '--pool-workers': str(options.pool_workers),
        '--adapt-every': str(options.adapt_every),
        '--adapt-swaps': str(options.adapt_swaps),
        '--pcie-frac': str(options.pcie_frac),
        '--prefill': str(options.prefill_batch or 64),
    }
    args = reference['common_args'][:]
    if options.spec_width > 1:
        values['--spec'] = str(options.spec_width)
    if options.spec_split is True:
        args = [a for a in args if a not in ('--spec-split', '--no-spec-split')] + ['--spec-split']
    elif options.spec_split is False:
        args = [a for a in args if a not in ('--spec-split', '--no-spec-split')] + ['--no-spec-split']
    elif options.spec_width == 2 and not any(key in args for key in ('--spec-split', '--no-spec-split')):
        args.append('--spec-split')
    for key in ('--native', '--ple-gguf'):
        if key in args:
            values[key] = root / 'gguf' / Path(args[args.index(key) + 1]).name
    if options.ple_table is not None:
        if '--ple-gguf' in args:
            values['--ple-gguf'] = options.ple_table
        else:
            args.extend(['--ple-gguf', str(options.ple_table)])
    for key, value in values.items():
        if key in args:
            args[args.index(key) + 1] = str(value)
        else:
            args.extend([key, str(value)])
    for path in (root / 'pack' / 'dense.bin', root / 'pack' / 'index.txt', options.profile):
        if not path.is_file():
            raise RuntimeError(f'Missing worker input: {path}')
    return args


def configure_runtime_env(env, runtime_dir):
    if os.name == 'nt':
        env['PATH'] = str(runtime_dir) + os.pathsep + env.get('PATH', '')
    else:
        existing = env.get('LD_LIBRARY_PATH', '')
        env['LD_LIBRARY_PATH'] = str(runtime_dir) + (os.pathsep + existing if existing else '')


def configure_dflash(options, args, env):
    env['STRATA_TUNNEL_DRAFT_TAPS'] = options.draft_taps
    if options.role == 'head':
        args.extend(['--draft', 'dflash2', '--draft-model', str(options.draft_model),
                     '--mtp-draft-vocab', str(options.draft_vocab), '--draft-fallback', 'none',
                     '--draft-cap', str(options.spec_width), '--draft-conf', str(options.draft_conf)])


class ResidentStage:
    def __init__(self, options):
        self.options = options
        self.role = options.role
        self.layers = options.layers
        self.experts_per_layer = options.experts_per_layer
        self.row_bytes = options.row_bytes
        self.prefill_row_bytes = options.prefill_row_bytes
        self.begin, self.end = (0, options.cut) if self.role == 'head' else (options.cut, self.layers)
        self.folder = options.output_dir / options.run_id / self.role
        self.folder.mkdir(parents=True)
        self.status = StageStatus(options, [self.begin, self.end])
        self.bridge = self.worker = None
        self.requests = 0
        self.status.update('starting')
        try:
            pairs = read_expert_profile(options.profile, layers=self.layers, experts_per_layer=self.experts_per_layer)
            owned = (self.end - self.begin) * self.experts_per_layer
            if len(pairs) != owned or any(not self.begin <= layer < self.end for layer, _ in pairs):
                raise RuntimeError('The resident profile must contain every owned expert and no foreign layers')
            reference = read_json(options.workload)
            args = worker_args(options, reference) + ['--vision']
            env = {key: value for key, value in os.environ.items() if not key.startswith('STRATA_')}
            env.update(reference['environment'])
            env.update(STRATA_TUNNEL_RUN=options.run_id, STRATA_TUNNEL_ROLE=self.role, STRATA_TUNNEL_CUT=str(options.cut),
                       STRATA_TUNNEL_RESIDENT='1', STRATA_TUNNEL_CACHE_SCOPE='stage', STRATA_TUNNEL_MEMORY_SCOPE='stage',
                       STRATA_TUNNEL_FIXED_GPU_EXPERTS=str(options.fixed_gpu_experts), CUDA_VISIBLE_DEVICES='0')
            if options.partial_pin_gib > 0 or options.pcie_frac > 0:
                env['STRATA_PARTIAL_PIN'] = '1'
                if options.partial_pin_gib > 0:
                    env['STRATA_PARTIAL_PIN_GIB'] = str(options.partial_pin_gib)
            if options.prefill_batch:
                env['STRATA_TUNNEL_PREFILL_ROWS'] = str(options.prefill_batch)
            if options.spec_width > 1:
                configure_dflash(options, args, env)
            configure_runtime_env(env, options.runtime_dir)
            operation = 'tcp-connect-resident' if self.role == 'head' else 'tcp-listen-resident'
            self.bridge = Child([str(options.bridge), operation, options.run_id, str(options.port), options.ip],
                                self.folder / 'bridge.log', history_limit=80)
            self.bridge.expect('BRIDGE_READY' if self.role == 'head' else r'BRIDGE_LISTENING \d+', 30)
            self.worker = Child([str(options.engine), *args], self.folder / 'worker.log', env, stdin=self.role == 'head', history_limit=80)
            self.pid = self.worker.process.pid
            cache = self.worker.expect(r'SHM_CACHE \d+ \d+ \d+ \d+ \d+', 300, self.bridge)
            gpu, foreign_gpu, ram, foreign_ram, ram_bytes = map(int, cache.split()[1:])
            if foreign_gpu or foreign_ram or gpu != options.fixed_gpu_experts or gpu + ram != owned:
                raise RuntimeError(f'Resident expert layout failed: {cache}; expected {options.fixed_gpu_experts} GPU and {owned} total')
            self.worker.expect(f'SHM_READY {self.role} {self.pid} {self.begin} {self.end} {self.row_bytes}', 15, self.bridge)
            self.status.update('ready', worker_pid=self.pid, expert_gpu_slots=gpu, expert_ram_slots=ram,
                               expert_ram_bytes=ram_bytes, context_tokens=int(args[args.index('--max-context') + 1]))
        except BaseException:
            self.close('failed')
            raise

    def alive(self):
        return self.worker and self.bridge and self.worker.process.poll() is None and self.bridge.process.poll() is None

    def complete(self, line, read_bytes, prefill, reused, spec):
        expected = rf'SHM_DONE {self.role} {self.pid} {self.begin} {self.end} {self.end-self.begin} (\d+) (\d+)'
        match = re.fullmatch(expected, line)
        if not match:
            raise RuntimeError(f'Unexpected worker completion: {line}')
        steps, sent = map(int, match.groups())
        frames, rows, prefill_bytes = prefill
        windows, offered, accepted, window_bytes, feedback_bytes = spec
        verified = windows + accepted
        width = self.options.prefill_batch
        if (not 0 <= reused < steps or not 0 <= rows < steps - reused or (rows and not width) or
                (rows and frames != (rows + width - 1) // width) or
                prefill_bytes != rows * self.prefill_row_bytes or
                not 0 <= accepted <= offered or verified > steps - reused - rows or
                read_bytes != [0] * (steps - reused) or
                sent != (steps - reused - rows - verified) * self.row_bytes + prefill_bytes + window_bytes):
            raise RuntimeError('Resident request had expert SSD reads or an invalid hand-off count')
        self.bridge.expect(f'BRIDGED {steps} {sent}', 15, self.worker)
        if feedback_bytes:
            self.bridge.expect(f'BRIDGE_FEEDBACK {feedback_bytes}', 15, self.worker)
        self.requests += 1
        return steps, sent

    def generate(self, work, emit, grid=None, embeddings=None):
        count = work['requested_tokens']
        prompt = work['prompt_ids']
        hold = work.get('reasoning_budget_tokens') or 0
        control = f'hold={hold}:{work["reasoning_close_token"]} ' if hold else ''
        control += 'eos=' + ','.join(map(str, work['eos_ids'])) + ' '
        fields = (str(grid) if grid else '', str(embeddings) if embeddings else '')
        if any(re.search(r'[\r\n\t]', field) for field in fields):
            raise ValueError('An embedding path contains an invalid control character')
        batched = bool(self.options.prefill_batch)
        self.status.update('prefilling', prompt_tokens=len(prompt), prompt_tokens_processed=0 if batched else None,
                           requested_tokens=count, generated_tokens=0, reused=0, drafts_proposed=0, drafts_accepted=0,
                           ttft_ms=None, decode_tokens_s=None)
        self.worker.process.stdin.write('\t'.join((*fields, f'GEN {count} temperature=0 {control}' + ','.join(map(str, prompt)))) + '\n')
        self.worker.process.stdin.flush()
        received, outcome, reads = [], None, []
        prefill = (0, 0, 0)
        reused = 0
        spec = (0, 0, 0, 0, 0)
        adapt = (0, 0, 0, 0)
        expert_stats = (0, 0, 0, 0, 0, 0, 0, 0)
        peer_wait_us = 0
        prefill_compute_us = 0
        started = time.perf_counter()
        deadline = started + self.options.request_timeout
        while True:
            at, line = self.worker.next_line(deadline, self.bridge)
            if re.fullmatch(r'T \d+', line):
                received.append(at)
                span = at - received[0]
                self.status.update('decoding' if len(received) == 1 else None, generated_tokens=len(received),
                                   prompt_tokens_processed=len(prompt), ttft_ms=(received[0]-started)*1000,
                                   decode_tokens_s=(len(received)-1)/span if span else None)
                emit(int(line[2:]))
            elif line.startswith('SHM_PREFILL_PROGRESS '):
                self.status.update(prompt_tokens_processed=int(line.split()[1]))
            elif line.startswith('SHM_REUSED '):
                reused = int(line.split()[1])
                self.status.update(reused=reused, prompt_tokens_processed=reused if batched else None)
            elif line.startswith('SHM_SPEC '):
                spec = tuple(map(int, line.split()[1:]))
            elif line.startswith('SHM_ADAPT '):
                vals = tuple(map(int, line.split()[1:]))
                adapt = vals if len(vals) >= 4 else (*vals, 0)
            elif line.startswith('SHM_EXPERT_STATS '):
                expert_stats = tuple(map(int, line.split()[1:]))
            elif line.startswith('SHM_PEER_WAIT '):
                peer_wait_us = int(line.split()[1])
            elif line.startswith('SHM_PREFILL_DONE '):
                prefill = tuple(map(int, line.split()[1:]))
            elif line.startswith('SHM_PREFILL_COMPUTE_US '):
                prefill_compute_us = int(line.split()[1])
            elif line.startswith('SHM_GENERATION '):
                outcome = line.split()[1:]
            elif line.startswith('SHM_FILE_BYTES '):
                reads = list(map(int, line.split()[1:]))
            elif line.startswith('SHM_DONE '):
                steps, sent = self.complete(line, reads, prefill, reused, spec)
                break
        if not 0 <= reused < len(prompt) or prefill[1] != (len(prompt) - reused - 1 if batched else 0):
            raise RuntimeError('The resident stages did not batch the expected prompt positions')
        if not outcome or int(outcome[0]) != len(received) or steps != len(prompt) + len(received) - 1:
            raise RuntimeError('Resident head completion did not match the request')
        ttft = (received[0] - started) * 1000
        decode = (received[-1] - received[0]) * 1000
        h_hits, h_look, h_off, h_ram, h_file, h_fbytes, h_uniq, h_calls = expert_stats
        h_hit_rate = round(h_hits / h_look, 4) if h_look else None
        h_routed = h_look + h_off
        h_pcie_share = round(h_off / h_routed, 4) if h_routed else None
        h_file_mb = round(h_fbytes / 1e6, 3)
        h_peer_wait_ms = round(peer_wait_us / 1000, 2)
        h_adapt_ms = round(adapt[2] / 1000, 2)
        h_adapt_blocked_ms = round(adapt[3] / 1000, 2)
        h_avg_uniq = round(h_uniq / h_calls, 2) if h_calls else None
        ms_per_win = round(decode / spec[0], 2) if spec[0] else None
        tok_per_win = round((spec[0] + spec[2]) / spec[0], 3) if spec[0] else None
        self.status.update('ready', generated_tokens=len(received), expert_file_bytes=h_fbytes, forward_payload_bytes=sent,
                           draft_windows=spec[0], drafts_proposed=spec[1], drafts_accepted=spec[2],
                           tokens_per_window=round(tok_per_win, 2) if tok_per_win is not None else None,
                           ms_per_window=ms_per_win,
                           hit_rate=h_hit_rate, pcie_share=h_pcie_share,
                           ram_blobs=h_ram, file_blobs=h_file, file_mb=h_file_mb,
                           peer_wait_ms=h_peer_wait_ms, avg_unique_experts_per_layer=h_avg_uniq,
                           adapt_rounds=adapt[0], adapt_swaps=adapt[1], adapt_ms=h_adapt_ms,
                           adapt_blocked_ms=h_adapt_blocked_ms,
                           requests_served=self.requests)
        head_stats = {
            'hits': h_hits, 'lookups': h_look, 'offloaded': h_off,
            'hit_rate': h_hit_rate, 'pcie_share': h_pcie_share,
            'ram_blobs': h_ram, 'file_blobs': h_file, 'file_mb': h_file_mb,
            'unique_experts': h_uniq, 'layer_calls': h_calls,
            'avg_unique_experts_per_layer': h_avg_uniq,
            'peer_wait_ms': h_peer_wait_ms,
            'adapt_rounds': adapt[0], 'adapt_swaps': adapt[1],
            'adapt_ms': h_adapt_ms, 'adapt_blocked_ms': h_adapt_blocked_ms,
        }
        return {'steps': steps, 'bytes': sent, 'request': self.requests, 'generated': len(received),
                'prompt_tokens': len(prompt), 'prompt_ms': ttft, 'decode_ms': decode, 'reused': reused,
                'draft_windows': spec[0], 'draft_offered': spec[1], 'draft_accepted': spec[2],
                'drafts_offered': spec[1], 'drafts_accepted': spec[2],
                'tokens_per_window': tok_per_win, 'ms_per_window': ms_per_win,
                'adapt_rounds': adapt[0], 'adapt_swaps': adapt[1], 'adapt_ms': h_adapt_ms,
                'adapt_blocked_ms': h_adapt_blocked_ms,
                'peer_wait_ms': h_peer_wait_ms,
                'hits': h_hits, 'lookups': h_look, 'offloaded': h_off,
                'ram_blobs': h_ram, 'file_blobs': h_file, 'file_mb': h_file_mb,
                'avg_unique_experts_per_layer': h_avg_uniq,
                'head_stats': head_stats,
                'prefill_batches': prefill[0], 'prefill_positions': prefill[1],
                'head_prefill_compute_ms': prefill_compute_us / 1000,
                'finish': 'stop' if outcome[3] == 'eos' else 'length'}

    def follow(self, stop):
        reads = []
        prefill = (0, 0, 0)
        prefill_compute_us = 0
        reused = 0
        spec = (0, 0, 0, 0, 0)
        adapt = (0, 0, 0, 0)
        expert_stats = (0, 0, 0, 0, 0, 0, 0, 0)
        peer_wait_us = 0
        while not stop.is_set():
            try:
                _, line = self.worker.events.get(timeout=0.5)
            except queue.Empty:
                bridge_exit = self.bridge.process.poll()
                if bridge_exit == 0:
                    # The bridge can forward the shutdown acknowledgement before the engine finishes freeing CUDA resources.
                    self.worker.wait(8)
                    return
                if bridge_exit is not None:
                    raise RuntimeError(f'Resident bridge exited unexpectedly: {self.bridge.lines[-4:]}')
                continue
            if line is None:
                self.worker.wait(5)
                self.bridge.wait(5)
                return
            if line == 'SHM_REQUEST':
                prefill = (0, 0, 0)
                prefill_compute_us = 0
                reused = 0
                spec = (0, 0, 0, 0, 0)
                adapt = (0, 0, 0, 0)
                expert_stats = (0, 0, 0, 0, 0, 0, 0, 0)
                peer_wait_us = 0
                self.status.update('running')
            elif line.startswith('SHM_REUSED '):
                reused = int(line.split()[1])
                self.status.update(reused=reused)
            elif line.startswith('SHM_SPEC '):
                spec = tuple(map(int, line.split()[1:]))
            elif line.startswith('SHM_ADAPT '):
                vals = tuple(map(int, line.split()[1:]))
                adapt = vals if len(vals) >= 4 else (*vals, 0)
            elif line.startswith('SHM_EXPERT_STATS '):
                expert_stats = tuple(map(int, line.split()[1:]))
            elif line.startswith('SHM_PEER_WAIT '):
                peer_wait_us = int(line.split()[1])
            elif line.startswith('SHM_PREFILL_DONE '):
                prefill = tuple(map(int, line.split()[1:]))
            elif line.startswith('SHM_PREFILL_COMPUTE_US '):
                prefill_compute_us = int(line.split()[1])
            elif line.startswith('SHM_FILE_BYTES '):
                reads = list(map(int, line.split()[1:]))
            elif line.startswith('SHM_DONE '):
                steps, sent = self.complete(line, reads, prefill, reused, spec)
                t_hits, t_look, t_off, t_ram, t_file, t_fbytes, t_uniq, t_calls = expert_stats
                t_hit_rate = round(t_hits / t_look, 4) if t_look else None
                t_routed = t_look + t_off
                t_pcie_share = round(t_off / t_routed, 4) if t_routed else None
                t_file_mb = round(t_fbytes / 1e6, 3)
                t_peer_wait_ms = round(peer_wait_us / 1000, 2)
                t_adapt_ms = round(adapt[2] / 1000, 2)
                t_adapt_blocked_ms = round(adapt[3] / 1000, 2)
                t_avg_uniq = round(t_uniq / t_calls, 2) if t_calls else None
                self.status.update('ready', expert_file_bytes=t_fbytes, forward_payload_bytes=sent,
                                   hit_rate=t_hit_rate, pcie_share=t_pcie_share,
                                   ram_blobs=t_ram, file_blobs=t_file, file_mb=t_file_mb,
                                   peer_wait_ms=t_peer_wait_ms, avg_unique_experts_per_layer=t_avg_uniq,
                                   adapt_rounds=adapt[0], adapt_swaps=adapt[1], adapt_ms=t_adapt_ms,
                                   adapt_blocked_ms=t_adapt_blocked_ms,
                                   requests_served=self.requests)
                if prefill[0]:
                    print(f'RESIDENT_PREFILL {self.requests} {prefill_compute_us}', flush=True)
                print(
                    f'RESIDENT_STATS {self.requests} {t_hits} {t_look} {t_off} {t_ram} {t_file} '
                    f'{t_fbytes} {t_uniq} {t_calls} {peer_wait_us} '
                    f'{adapt[0]} {adapt[1]} {adapt[2]} {adapt[3]}',
                    flush=True,
                )
                print(f'RESIDENT_DONE {self.requests} {steps} {sent}', flush=True)

    def close(self, phase='stopped'):
        if self.worker and self.worker.process.poll() is None and self.role == 'head':
            try:
                self.worker.process.stdin.write('QUIT\n')
                self.worker.process.stdin.flush()
                self.worker.wait(8)
                self.bridge.wait(5)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        for child in (self.worker, self.bridge):
            if child:
                child.close()
        self.status.update(phase)


def run_resident_tail(options):
    import sys

    stop = threading.Event()

    def parent_lifetime():
        while os.read(sys.stdin.fileno(), 1):
            pass
        stop.set()

    threading.Thread(target=parent_lifetime, daemon=True).start()
    stage = ResidentStage(options)
    try:
        print(f'RESIDENT_READY tail {stage.pid}', flush=True)
        stage.follow(stop)
    except BaseException:
        stage.close('failed')
        raise
    else:
        stage.close()
        print('RESIDENT_STOPPED tail', flush=True)


def run_stage(options):
    reference = read_json(options.workload or options.reference)
    expected_arm = None
    expected = None
    prompt = reference['prompt_ids']
    count = reference['requested_tokens']
    control = ''
    if reference['version'] not in ('0.1.69', '0.1.70', '0.1.71', '0.1.72') or type(count) is not int or count < (1 if options.workload else 2):
        raise RuntimeError('Invalid Strata workload/reference version or output token count')
    if options.workload:
        eos = reference['eos_ids']
        if not eos or any(type(token) is not int or token < 0 for token in eos):
            raise RuntimeError('A workload needs an array of EOS token IDs')
        budget = reference.get('reasoning_budget_tokens', 0)
        if type(budget) is not int or not 0 <= budget < count:
            raise RuntimeError('Invalid workload reasoning budget')
        if budget:
            closing_token = reference['reasoning_close_token']
            if type(closing_token) is not int or closing_token < 0:
                raise RuntimeError('Invalid closing token for the reasoning budget')
            control += f'hold={budget}:{closing_token} '
        control += 'eos=' + ','.join(map(str, eos)) + ' '
    else:
        expected_arm = reference.get('expected_arm', 'unsplit')
        if expected_arm not in ('unsplit', 'lan_serial'):
            raise RuntimeError('Expected a token reference from an unsplit or serial TCP run')
        expected = reference['arms'][expected_arm]['tokens']
        if reference['status'] != 'match' or count != len(expected):
            raise RuntimeError('Use a reference with a complete list of greedy output tokens')
    args = worker_args(options, reference)
    head = options.role == 'head'
    begin, end = (0, options.cut) if head else (options.cut, options.layers)
    owned_experts = (end - begin) * options.experts_per_layer
    if options.fixed_gpu_experts is not None:
        pairs = read_expert_profile(options.profile, layers=options.layers, experts_per_layer=options.experts_per_layer)
        if len(pairs) != owned_experts or any(not begin <= layer < end for layer, _ in pairs):
            raise RuntimeError(f'The fixed profile must list all {owned_experts} owned experts and no foreign layers')
    steps = len(prompt) + count - 1
    env = {key: value for key, value in os.environ.items() if not key.startswith('STRATA_')}
    env.update(reference['environment'])
    env.update(STRATA_TUNNEL_RUN=options.run_id, STRATA_TUNNEL_ROLE=options.role, STRATA_TUNNEL_CUT=str(options.cut),
               STRATA_TUNNEL_CACHE_SCOPE='stage', STRATA_TUNNEL_MEMORY_SCOPE='stage', CUDA_VISIBLE_DEVICES='0')
    if options.partial_pin_gib > 0 or options.pcie_frac > 0:
        env['STRATA_PARTIAL_PIN'] = '1'
        if options.partial_pin_gib > 0:
            env['STRATA_PARTIAL_PIN_GIB'] = str(options.partial_pin_gib)
    if options.fixed_gpu_experts is not None:
        env['STRATA_TUNNEL_FIXED_GPU_EXPERTS'] = str(options.fixed_gpu_experts)
    if options.vision_grid is not None:
        args.append('--vision')
        env['STRATA_TUNNEL_VISION_GRID'] = str(options.vision_grid)
        if head:
            env['STRATA_TUNNEL_VISION_EMBEDDINGS'] = str(options.vision_embeddings)
    if options.spec_width > 1:
        if options.drafter == 'dflash2':
            configure_dflash(options, args, env)
        else:
            env['STRATA_TUNNEL_DRAFT_MTP'] = '1'
            if head:
                args.extend(['--mtp', str(options.mtp_runtime),
                             '--mtp-window', args[args.index('--max-context') + 1],
                             '--spec-min-p', str(options.draft_conf)])
    configure_runtime_env(env, options.runtime_dir)
    device = subprocess.check_output(['nvidia-smi', '-i', '0', '--query-gpu=name,pci.bus_id,driver_version',
                                      '--format=csv,noheader'], encoding='utf-8').strip()

    folder = options.output_dir / options.run_id / options.role
    folder.mkdir(parents=True)
    status = StageStatus(options, [begin, end])
    status.update('starting', requested_tokens=count if head else None, prompt_tokens=len(prompt),
                  context_tokens=int(args[args.index('--max-context') + 1]),
                  reasoning_budget_tokens=reference.get('reasoning_budget_tokens', 0) if options.workload else 0)
    with options.engine.open('rb') as binary, options.profile.open('rb') as profile:
        report = {'status': 'running', 'run_id': options.run_id, 'role': options.role, 'host': socket.gethostname(),
                  'gpu': device, 'model_revision': reference['model_revision'],
                  'engine_sha256': hashlib.file_digest(binary, 'sha256').hexdigest(),
                  'profile_sha256': hashlib.file_digest(profile, 'sha256').hexdigest(), 'worker_args': args,
                  'layer_range': [begin, end], 'spec_width': options.spec_width, 'reference_arm': expected_arm,
                  'prompt_tokens': len(prompt), 'requested_tokens': count}
    if options.workload:
        report.update(reasoning_effort=reference.get('reasoning_effort'),
                      reasoning_budget_tokens=reference.get('reasoning_budget_tokens', 0))
    if options.fixed_gpu_experts is not None:
        report['fixed_gpu_experts'] = options.fixed_gpu_experts
    if options.vision_grid is not None:
        report['vision_grid_sha256'] = hashlib.sha256(options.vision_grid.read_bytes()).hexdigest()
    bridge = worker = None
    try:
        operation = 'tcp-connect' if head else 'tcp-listen'
        bridge = Child([str(options.bridge), operation, options.run_id, str(options.port), options.ip], folder / 'bridge.log')
        if head:
            bridge.expect('BRIDGE_READY', 30)
        else:
            print(bridge.expect(r'BRIDGE_LISTENING \d+', 15), flush=True)

        worker = Child([str(options.engine), *args], folder / 'worker.log', env, stdin=head)
        pid = worker.process.pid
        marker = f'SHM_READY {options.role} {pid} {begin} {end} {options.row_bytes}'
        cache = worker.expect(r'SHM_CACHE \d+ \d+ \d+ \d+ \d+', 300, bridge)
        gpu_slots, foreign_gpu, ram_slots, foreign_ram, ram_bytes = map(int, cache.split()[1:])
        report.update(expert_cache=cache, expert_gpu_slots=gpu_slots, expert_ram_slots=ram_slots,
                      foreign_gpu_experts=foreign_gpu, foreign_ram_experts=foreign_ram, expert_ram_bytes=ram_bytes)
        if foreign_gpu or foreign_ram or not gpu_slots or (not ram_slots and gpu_slots < owned_experts):
            raise RuntimeError('Worker expert cache was not restricted to its own layers')
        if options.fixed_gpu_experts is not None and gpu_slots != options.fixed_gpu_experts:
            raise RuntimeError(f'Fixed GPU profile needs {options.fixed_gpu_experts} experts, loaded {gpu_slots}')
        if options.require_resident_experts and gpu_slots + ram_slots != owned_experts:
            raise RuntimeError(f'Worker kept {gpu_slots + ram_slots} of its {owned_experts} experts in VRAM or RAM')
        print(worker.expect(marker, 300, bridge), flush=True)
        status.update('prefilling' if head else 'ready', expert_gpu_slots=gpu_slots,
                      expert_ram_slots=ram_slots, expert_ram_bytes=ram_bytes)
        tokens, elapsed = [], []
        if head:
            token_ids = ','.join(map(str, prompt))
            started_at = time.perf_counter()
            worker.process.stdin.write(f'GEN {count} temperature=0 {control}{token_ids}\n')
            worker.process.stdin.close()
        done_pattern = rf'SHM_DONE {options.role} {pid} {begin} {end} {end - begin} (\d+) (\d+)'
        deadline = time.perf_counter() + (options.request_timeout or (300 if head else 600))
        while True:
            received_at, line = worker.next_line(deadline, bridge)
            match = re.fullmatch(r'T (\d+)', line)
            if head and match:
                tokens.append(int(match[1]))
                if options.stream_tokens:
                    print(line, flush=True)
                elapsed.append(received_at - started_at)
                span = elapsed[-1] - elapsed[0]
                status.update('decoding' if len(tokens) == 1 else None, generated_tokens=len(tokens),
                              ttft_ms=1000 * elapsed[0],
                              decode_tokens_s=(len(tokens) - 1) / span if span > 0 else None)
            completion = re.fullmatch(done_pattern, line)
            if completion:
                done = line
                break
        worker.wait(25)
        bridge.wait(25)
        observed_steps, logical_bytes = map(int, completion.groups())
        if logical_bytes != observed_steps * options.row_bytes or not len(prompt) <= observed_steps <= steps:
            raise RuntimeError('Invalid committed position count')
        if not options.workload and observed_steps != steps:
            raise RuntimeError('Parity reference ended before its requested length')
        steps = observed_steps
        generated = steps - len(prompt) + 1
        report['generated_tokens'] = generated
        activation_bytes = steps * options.row_bytes
        if options.spec_width > 1:
            stats = [line for line in worker.lines if line.startswith('SHM_SPEC ')]
            if len(stats) != 1:
                raise RuntimeError('Missing speculative verification counts')
            windows, proposed, accepted, activation_bytes, feedback_bytes = map(int, stats[0].split()[1:])
            if not 0 < windows <= steps or accepted != steps - windows or accepted > proposed:
                raise RuntimeError('Inconsistent speculative verification counts')
            if f'BRIDGE_FEEDBACK {feedback_bytes}' not in bridge.lines:
                raise RuntimeError('Verifier feedback byte totals differ from the worker')
            report.update(draft=options.drafter, draft_host='head', target_windows=windows, drafts_proposed=proposed,
                          drafts_accepted=accepted, draft_conf=options.draft_conf, reverse_payload_bytes=feedback_bytes)
        forwarded = f'BRIDGED {steps} {activation_bytes}'
        if forwarded not in bridge.lines:
            raise RuntimeError('Bridge frame or byte totals differ from the worker')
        if [line for line in worker.lines if line.startswith('SHM_CACHE ')] != [cache]:
            raise RuntimeError('Worker reported inconsistent expert inventories')
        counters = [line for line in worker.lines if line.startswith('SHM_FILE_BYTES ')]
        read_bytes = list(map(int, counters[0].split()[1:])) if len(counters) == 1 else []
        if len(read_bytes) != steps:
            raise RuntimeError('Worker expert I/O count does not cover every position')
        report.update(worker_summary=done, bridge_summary=forwarded,
                      expert_file_bytes=sum(read_bytes), expert_decode_file_bytes=sum(read_bytes[len(prompt):]),
                      forward_payload_bytes=activation_bytes)
        vram = [line for line in worker.lines if line.startswith('SHM_VRAM ')]
        if len(vram) == 1:
            report['vram_free_bytes_at_ready'], report['vram_total_bytes'] = map(int, vram[0].split()[1:])
        adapt_lines = [line for line in worker.lines if line.startswith('SHM_ADAPT ')]
        if len(adapt_lines) == 1:
            a_rounds, a_swaps, a_us = map(int, adapt_lines[0].split()[1:])
            report.update(adapt_rounds=a_rounds, adapt_swaps=a_swaps, adapt_ms=a_us / 1000)
        if options.require_resident_experts and sum(read_bytes):
            raise RuntimeError('Stage read expert weights from SSD during the request')
        if head:
            report['tokens'] = tokens
            if len(tokens) != generated:
                raise RuntimeError('Output token count differs from the committed position count')
            report.update(ttft_ms=1000 * elapsed[0],
                          decode_tokens_s=(generated - 1) / (elapsed[-1] - elapsed[0]) if generated > 1 else None)
            if options.workload:
                outcomes = [re.fullmatch(r'SHM_GENERATION (\d+) (\d+) ([01]) (eos|length)', line)
                            for line in worker.lines if line.startswith('SHM_GENERATION ')]
                if len(outcomes) != 1 or not outcomes[0] or int(outcomes[0][1]) != generated:
                    raise RuntimeError('Missing workload completion counters')
                report.update(reasoning_tokens=int(outcomes[0][2]), reasoning_forced=outcomes[0][3] == '1',
                              finish_reason=outcomes[0][4])
            else:
                report['expected'] = expected
            if expected is not None and tokens != expected:
                mismatch = next((i for i, pair in enumerate(zip(tokens, expected), 1) if pair[0] != pair[1]), None)
                raise RuntimeError(f'Token parity failed, first differing position {mismatch}; received {len(tokens)} of {count}')
        report['status'] = 'complete' if options.workload else 'match'
    except Exception as error:
        report.update(status='error', error=str(error))
        raise
    finally:
        for child in (worker, bridge):
            if child:
                child.close()
        metrics = ('expert_gpu_slots', 'expert_ram_slots', 'expert_ram_bytes', 'expert_file_bytes',
                   'draft_windows', 'drafts_proposed', 'drafts_accepted', 'tokens_per_window',
                   'adapt_rounds', 'adapt_swaps', 'adapt_ms',
                   'ttft_ms', 'decode_tokens_s',
                   'forward_payload_bytes', 'reverse_payload_bytes')
        status.update({'match': 'verified', 'complete': 'complete'}.get(report['status'], 'failed'),
                      **{key: report[key] for key in metrics if key in report})
        path = folder / 'stage.json'
        path.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        print('STAGE_REPORT ' + str(path), flush=True)
    print(json.dumps(report), flush=True)


def parse_options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('role', choices=('head', 'tail'))
    parser.add_argument('--preset', choices=('iq3-dflash2',), help='validated full-resident IQ3 DFlash2 configuration')
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--ip', default='127.0.0.1', help='exact numeric IPv4 to bind or connect')
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--cut', type=int, default=DEFAULT_CUT, help='first layer on the tail')
    parser.add_argument('--layers', type=int, default=LAYERS, help='total model layers (default 48)')
    parser.add_argument('--experts-per-layer', type=int, default=EXPERTS_PER_LAYER, help='routed experts per layer (default 512)')
    parser.add_argument('--row-bytes', type=int, default=ROW_BYTES, help='handoff activation bytes per decode row (default 51216)')
    parser.add_argument('--prefill-row-bytes', type=int, default=PREFILL_ROW_BYTES, help='handoff bytes per prefill row (default 40964)')
    parser.add_argument('--expert-slots', type=int)
    parser.add_argument('--fixed-gpu-experts', type=int,
                        help='require this many GPU experts from a complete, stage-only ranked profile')
    parser.add_argument('--resident-gib', type=float)
    parser.add_argument('--require-resident-experts', action='store_true')
    parser.add_argument('--pool-workers', type=int, default=2, help='CPU expert thread pool worker count')
    parser.add_argument('--adapt-every', type=int, default=0, help='dynamic RAM<->VRAM expert swap interval in windows')
    parser.add_argument('--adapt-swaps', type=int, default=0, help='max dynamic RAM<->VRAM expert swaps per round')
    parser.add_argument('--pcie-frac', type=float, default=0.0, help='PCIe DMA miss share (0..1)')
    parser.add_argument('--partial-pin-gib', type=float, default=0.0, help='CUDA-registered hot RAM prefix in GiB')
    parser.add_argument('--spec-width', type=int, help='1 disables drafting, 2–8 sets the verifier window')
    parser.add_argument('--spec-split', action=argparse.BooleanOptionalAction, default=None,
                        help='verify speculative positions in 2 groups (--spec-split) or 1 joint batch (--no-spec-split)')
    parser.add_argument('--drafter', choices=('dflash2', 'mtp'), default='dflash2')
    parser.add_argument('--draft-taps', help="ordered tap layer IDs from the same DFlash2 pack")
    parser.add_argument('--draft-model', type=lambda value: Path(value).resolve(strict=True))
    parser.add_argument('--draft-vocab', type=lambda value: Path(value).resolve(strict=True))
    parser.add_argument('--mtp-runtime', type=lambda value: Path(value).resolve(strict=True))
    parser.add_argument('--draft-conf', type=float, default=0.7)
    for option in ('engine', 'bridge', 'model-root', 'runtime-dir', 'profile'):
        parser.add_argument('--' + option, type=lambda value: Path(value).resolve(strict=True), required=True)
    parser.add_argument('--ple-table', type=lambda value: Path(value).resolve(strict=True),
                        help='standalone PLE GGUF from the same model revision')
    parser.add_argument('--vision-grid', type=lambda value: Path(value).resolve(strict=True))
    parser.add_argument('--vision-embeddings', type=lambda value: Path(value).resolve(strict=True))
    parser.add_argument('--stream-tokens', action='store_true')
    parser.add_argument('--resident-tail', action='store_true', help='keep the tail resident for an attached head')
    parser.add_argument('--prefill-batch', type=int, default=0, help='experimental resident text prompt batch size')
    request = parser.add_mutually_exclusive_group()
    request.add_argument('--reference', type=lambda value: Path(value).resolve(strict=True))
    request.add_argument('--workload', type=lambda value: Path(value).resolve(strict=True),
                         help='run a greedy request with EOS and thinking budget, without assuming reference tokens')
    parser.add_argument('--request-timeout', type=int, help='wall-clock time allowed for prompt ingestion and generation')
    parser.add_argument('--output-dir', type=Path, default=PROJECT / 'artifacts/qwen-tcp-relay')
    parser.add_argument('--monitor-state-dir', type=Path,
                        default=Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'StrataTunnel/monitor')
    parser.add_argument('--resident', action='store_true', help='enable the resident service worker protocol')
    options = parser.parse_args(argv)
    options.resident = options.resident or options.resident_tail
    if options.ple_table is not None and not options.ple_table.is_file():
        parser.error('--ple-table must be a GGUF file')
    preset = options.preset == 'iq3-dflash2'
    if options.expert_slots is None:
        options.expert_slots = 2400 if preset else 640
    if options.resident_gib is None:
        options.resident_gib = 25 if preset else 10
    if options.spec_width is None:
        options.spec_width = 2 if preset else 1
    if preset:
        options.require_resident_experts = True
        if not options.workload:
            options.reference = options.reference or IQ3_REFERENCE
        if options.spec_width > 1 and options.drafter == 'dflash2':
            options.draft_taps = options.draft_taps or '5,15,25,35,45'
    if not options.workload and (options.reference is None or not options.reference.is_file()):
        parser.error('Use --reference FILE or the bundled reference in --preset iq3-dflash2')
    if options.workload and (not options.workload.is_file() or
                             (options.spec_width != 1 and not (options.resident and options.drafter == 'dflash2'))):
        parser.error('--workload requires serial verification or resident DFlash2')
    if options.resident_tail and (options.role != 'tail' or not options.workload or not options.fixed_gpu_experts or options.vision_grid):
        parser.error('--resident-tail requires a fixed tail and boot workload')
    if options.prefill_batch and (not 2 <= options.prefill_batch <= MAX_PREFILL_BATCH or not options.workload or not options.fixed_gpu_experts):
        parser.error(f'--prefill-batch requires the fixed resident profile and a size of 2–{MAX_PREFILL_BATCH}')
    if options.vision_grid:
        if not options.workload or not options.vision_grid.is_file() or (options.role == 'head') != bool(options.vision_embeddings):
            parser.error('Tunnel vision needs a serial workload and a grid on both stages, with embeddings only on the head')
        if options.vision_embeddings and not options.vision_embeddings.is_file():
            parser.error('Tunnel vision embeddings must be a file')
    elif options.vision_embeddings:
        parser.error('Tunnel vision embeddings require a grid')
    if options.request_timeout is not None and options.request_timeout <= 0:
        parser.error('--request-timeout must be positive')
    if not re.fullmatch(r'[0-9a-fA-F]{32}', options.run_id):
        parser.error('--run-id must be 32 hexadecimal digits')
    if not 0 <= options.port <= 65535 or (options.role == 'head' and not options.port):
        parser.error('Invalid TCP port, or missing head --port')
    if options.layers < 4 or options.experts_per_layer < 1 or options.row_bytes < 16 or options.prefill_row_bytes < 16:
        parser.error('Invalid model geometry options (--layers/--experts-per-layer/--row-bytes/--prefill-row-bytes)')
    total_experts = options.layers * options.experts_per_layer
    if not 2 <= options.cut < options.layers:
        parser.error(f'--cut must be between 2 and {options.layers - 1}')
    if not 1 <= options.expert_slots <= total_experts:
        parser.error(f'--expert-slots must be between 1 and {total_experts}')
    if options.fixed_gpu_experts is not None and not 1 <= options.fixed_gpu_experts <= total_experts:
        parser.error('--fixed-gpu-experts is out of range')
    if not 1 <= options.resident_gib < 2**34:
        parser.error('--resident-gib must be at least 1 and fit the engine byte counter')
    if not 1 <= options.spec_width <= 8 or not 0 <= options.draft_conf <= 1:
        parser.error('Invalid --spec-width or --draft-conf')
    has_dflash_files = options.draft_model is not None or options.draft_vocab is not None
    has_draft_files = has_dflash_files or options.mtp_runtime is not None
    if options.spec_width > 1:
        if options.role == 'tail' and has_draft_files:
            parser.error('Only the head loads draft weights and vocabulary')
        if options.drafter == 'dflash2':
            if options.mtp_runtime or not re.fullmatch(r'\d+(?:,\d+)*', options.draft_taps or ''):
                parser.error('DFlash2 needs --draft-taps from the draft pack on both hosts')
            if options.role == 'head' and not (options.draft_model and options.draft_vocab):
                parser.error('The DFlash2 head requires --draft-model and --draft-vocab')
        else:
            if options.draft_taps or has_dflash_files:
                parser.error('MTP uses --mtp-runtime on the head')
            if options.role == 'head' and not (options.mtp_runtime and options.mtp_runtime.is_dir()):
                parser.error('The MTP head requires --mtp-runtime')
    elif options.draft_taps or has_draft_files:
        parser.error('Draft options require --spec-width of at least 2')
    return options


if __name__ == '__main__':
    options = parse_options()
    if options.resident_tail:
        run_resident_tail(options)
    else:
        run_stage(options)
