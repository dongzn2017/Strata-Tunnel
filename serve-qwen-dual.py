"""Serve any configured two-host Strata Tunnel split through Strata's OpenAI-compatible API."""

import argparse
import collections
import hashlib
try:
    import msvcrt
except ImportError:
    msvcrt = None
try:
    import fcntl
except ImportError:
    fcntl = None
import os
from pathlib import Path
import queue
import runpy
import struct
import sys
import tempfile
import threading
import time

PROJECT = Path(__file__).resolve().parent
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
import tunnel_config as tc
from resident_cluster import Cluster, MAX_PREFILL_BATCH, resident_placement


DUAL = runpy.run_path(str(PROJECT / 'run-qwen-dual.py'))
OUTPUT = DUAL['OUTPUT']
CONTEXT = DUAL['CONTEXT']
MODEL_ID = tc.LEGACY_MODEL_ID
PROJECTOR_BYTES = tc.LEGACY_PROJECTOR_BYTES
PROJECTOR_SHA256 = tc.LEGACY_PROJECTOR_SHA256
IMAGE_PAD = tc.DEFAULT_IMAGE_PAD
EMBEDDING_WIDTH = tc.DEFAULT_N_EMBD
DEFAULT_OUTPUT = 8192
MAX_OUTPUT = 16_384


def build_grid(ids, embeddings, destination, *, image_pad=IMAGE_PAD, embedding_width=EMBEDDING_WIDTH):
    positions = [index for index, token in enumerate(ids) if token == image_pad]
    grids = []
    rows_total = 0
    with Path(embeddings).open('rb') as source:
        while header := source.read(20):
            if len(header) != 20 or len(grids) >= 64:
                raise ValueError('Invalid vision embeddings header or image count')
            magic, rows, nx, ny, width = struct.unpack('<4s4I', header)
            end = rows_total + rows
            if (magic != b'SVE1' or width != embedding_width or not 1 <= rows <= 16_384
                    or nx * ny != rows or end > len(positions)):
                raise ValueError('Image embeddings do not match the prompt or model')
            start = positions[rows_total]
            if start + rows >= len(ids) or positions[end - 1] != start + rows - 1:
                raise ValueError('An image requires contiguous image tokens followed by text or an end marker')
            digest = hashlib.sha256()
            remaining = rows * width * 4
            while remaining:
                block = source.read(min(remaining, 1024 * 1024))
                if not block:
                    raise ValueError('Truncated vision embeddings')
                digest.update(block)
                remaining -= len(block)
            grids.append(struct.pack('<III', start, nx, ny) + digest.digest())
            rows_total = end
    if not grids or rows_total != len(positions):
        raise ValueError('The prompt and vision embeddings have different image token counts')
    destination.write_bytes(struct.pack('<4sII', b'VPL2', len(ids), len(grids)) + b''.join(grids))


def _acquire_instance_lock(lock_file):
    if msvcrt is not None:
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
    elif fcntl is not None:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


class DualEngine:
    last = None
    batch = 0
    reused = 0

    def __init__(self, cluster, eos, hold_key, vision_enabled):
        self.cluster, self.eos, self.hold_key = cluster, eos, hold_key
        self.max_context = int(cluster.config['context'])
        vision_meta = cluster.model['vision']
        self.image_pad = int(vision_meta['image_pad_token'])
        self.embedding_width = int(vision_meta['embedding_width'])
        self.history_extra = collections.deque(maxlen=500)
        self.info = {
            'version': 'strata-tunnel-resident',
            'images': int(vision_enabled),
            'hold': 'hold',
            'cut': cluster.cut,
            'layers': cluster.layers,
            'head_pid': cluster.head.pid,
            'tail_pid': cluster.tail_pid,
            'requests_served': 0,
        }

    def alive(self):
        return self.cluster.alive()

    @property
    def progress(self):
        stage = self.cluster.head.status.data
        processed = stage.get('prompt_tokens_processed')
        if stage.get('phase') == 'prefilling' and processed is not None:
            return processed, stage['prompt_tokens']
        return None

    def generate(self, ids, max_new, sampling, cancel, embeddings=None):
        from serve.server import EngineDied

        max_new = min(max_new, MAX_OUTPUT)
        budget, close = (sampling or {}).get(self.hold_key, (0, None))
        budget = min(int(budget), max_new - 1)
        work = DUAL['make_workload'](self.cluster.config, ids, max_new, self.eos, budget, close)
        if cancel.is_set():
            return
        items = queue.SimpleQueue()
        temp = tempfile.TemporaryDirectory(prefix='vision-', dir=self.cluster.folder) if embeddings else None
        grid = Path(temp.name) / 'grid.bin' if temp else None
        try:
            if grid:
                build_grid(ids, embeddings, grid, image_pad=self.image_pad, embedding_width=self.embedding_width)
        except BaseException:
            temp.cleanup()
            raise

        def request():
            try:
                self.last = self.cluster.generate(work, items.put, grid, embeddings)
                self.reused = self.last['reused']
                self.info['requests_served'] = self.last['request']
                self.history_extra.append({
                    'request_seq': self.last.get('request'),
                    'peer_wait_ms': self.last.get('peer_wait_ms'),
                    'head_peer_wait_ms': self.last.get('head_peer_wait_ms'),
                    'tail_peer_wait_ms': self.last.get('tail_peer_wait_ms'),
                    'adapt_blocked_ms': self.last.get('adapt_blocked_ms'),
                    'head_adapt_blocked_ms': self.last.get('head_adapt_blocked_ms'),
                    'tail_adapt_blocked_ms': self.last.get('tail_adapt_blocked_ms'),
                    'ms_per_window': self.last.get('ms_per_window'),
                    'tokens_per_window': self.last.get('tokens_per_window'),
                    'accept_rate': self.last.get('accept_rate'),
                    'avg_unique_experts_per_layer': self.last.get('avg_unique_experts_per_layer'),
                    'head': self.last.get('head_stats'),
                    'tail': self.last.get('tail_stats'),
                })
            except Exception as error:
                print(f'Dual request {self.cluster.folder.name} failed: {error}', flush=True)
                items.put(EngineDied(f'Dual request failed. See {self.cluster.folder.name}: {error}'))
            finally:
                items.put(StopIteration)

        thread = threading.Thread(target=request, name='dual-api-request')
        thread.start()
        try:
            while not cancel.is_set():
                try:
                    event = items.get(timeout=2)
                except queue.Empty:
                    yield None
                    continue
                if event is StopIteration:
                    break
                if isinstance(event, Exception):
                    raise event
                yield event
        finally:
            # Strata owns the encoded file until this generator closes. The worker uses it during startup.
            thread.join()
            if temp:
                temp.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--port', type=int, default=8080, help='loopback upstream port for the existing LAN bridge')
    parser.add_argument('--cut', type=int, help='first layer assigned to the tail host, overriding the config')
    parser.add_argument('--context', type=int, help='maximum context length in tokens, overriding the config')
    parser.add_argument('--kv-format', help='KV cache format (e.g. k8v4, q8_0, f16), overriding the config')
    parser.add_argument('--kv-resident', type=int, help='GPU KV window cells (0 for full VRAM KV), overriding the config')
    parser.add_argument('--vram-reserve-mib', type=int, help='VRAM reserve in MiB, overriding the config')
    parser.add_argument('--model-id', help='OpenAI-compatible model ID exposed on /v1/models')
    parser.add_argument('--prefill-batch', type=int, help='text and image prefill rows per batch (0 for serial), overriding the config')
    parser.add_argument('--drafting', choices=('off', 'dflash2'), help='override the resident text draft mode')
    parser.add_argument('--draft-conf', type=float, help='minimum cumulative DFlash2 confidence (default 0.7)')
    parser.add_argument('--spec-width', type=int, help='DFlash2 verification window width (2-8, default 2)')
    parser.add_argument('--spec-split', action=argparse.BooleanOptionalAction, default=None,
                        help='verify window positions in 2 split groups (--spec-split) or 1 joint batch (--no-spec-split)')
    parser.add_argument('--pool-workers', type=int, help='CPU expert thread pool workers per host')
    parser.add_argument('--adapt-every', type=int, help='dynamic RAM<->VRAM expert swap interval in decode windows (0 disables)')
    parser.add_argument('--adapt-swaps', type=int, help='max dynamic RAM<->VRAM expert swaps per adaptive round')
    parser.add_argument('--pcie-frac', type=float, help='fraction of missed RAM experts streamed over PCIe DMA (0..1)')
    parser.add_argument('--deterministic', action=argparse.BooleanOptionalAction, default=None,
                        help='enable Strata v0.2.24 deterministic mode (STRATA_DETERMINISTIC=1)')
    parser.add_argument('--l2-prefetch', action=argparse.BooleanOptionalAction, default=None,
                        help='enable L2 weight prefetch + PDL overlap on supported GPUs')
    parser.add_argument('--route-prior', type=float,
                        help='opt-in lossy residency-biased routing bonus lambda (0=off, e.g. 1.0-2.0 for speed mode)')
    parser.add_argument('--route-tail-skip', type=int,
                        help='opt-in lossy tail expert skip rank (0=off, 1-9 skips missed experts at rank>=R)')
    parser.add_argument('--vision', action=argparse.BooleanOptionalAction, default=None,
                        help='enable configured vision assets or start a text-only API with --no-vision')
    parser.add_argument('--thinking-budget', type=int, default=2048,
                        help='default reasoning_budget_tokens cap for Qwen 3.8 Flash Next (default: 2048; 0 disables)')
    for role in ('head', 'tail'):
        parser.add_argument(f'--{role}-experts', type=int, help=f'fixed number of {role} GPU experts')
        parser.add_argument(f'--{role}-ram-gib', type=int, help=f'RAM budget in GiB for the {role} experts')
        parser.add_argument(f'--{role}-pool-workers', type=int, help=f'CPU expert thread pool workers on {role}')
        parser.add_argument(f'--{role}-adapt-every', type=int, help=f'adaptive expert swap interval on {role}')
        parser.add_argument(f'--{role}-adapt-swaps', type=int, help=f'max expert swaps per adaptive round on {role}')
        parser.add_argument(f'--{role}-pcie-frac', type=float, help=f'PCIe DMA expert miss share on {role} (0..1)')
        parser.add_argument(f'--{role}-partial-pin-gib', type=float, help=f'CUDA-registered hot RAM prefix GiB on {role}')
    args = parser.parse_args()

    config_path = args.config.resolve()
    raw_config = tc.read_json(config_path)
    overrides = {}
    for key in ('cut', 'context', 'kv_format', 'kv_resident', 'vram_reserve_mib', 'model_id',
                'prefill_batch', 'drafting', 'draft_conf', 'spec_width', 'spec_split',
                'pool_workers', 'adapt_every', 'adapt_swaps', 'pcie_frac', 'deterministic', 'l2_prefetch',
                'route_prior', 'route_tail_skip',
                'head_experts', 'tail_experts', 'head_ram_gib', 'tail_ram_gib',
                'head_pool_workers', 'tail_pool_workers', 'head_adapt_every', 'tail_adapt_every',
                'head_adapt_swaps', 'tail_adapt_swaps', 'head_pcie_frac', 'tail_pcie_frac',
                'head_partial_pin_gib', 'tail_partial_pin_gib'):
        value = getattr(args, key)
        if value is not None:
            overrides[key] = value
    if args.vision is False:
        raw_config.pop('vision', None)
    vision_settings = raw_config.get('vision') if args.vision is not False else None
    if args.vision is True and vision_settings is None:
        parser.error('--vision requires a vision section in the config')

    try:
        config = tc.resolve_tunnel_config(raw_config, base_dir=config_path.parent, overrides=overrides)
    except ValueError as error:
        parser.error(str(error))

    model_info = config['_resolved_model']
    placement = config['_resolved_placement']
    cut = int(config['cut'])
    layers = int(model_info['layers'])
    model_id = model_info['id']
    prefill_batch = int(config['prefill_batch'])
    drafting = config['drafting']

    head = config['head']
    DUAL['verify_table'](head.get('ple_table'), ple_cfg=model_info['ple'])
    tokenizer, vocab, template = DUAL['load_tokenizer'](head['model_root'])
    from serve.server import HOLD_KEY, Service, Vision, serve

    vision = None
    if (settings := vision_settings) is not None:
        mmproj = Path(settings['mmproj'])
        vision_meta = model_info['vision']
        exp_bytes = vision_meta.get('projector_bytes')
        exp_sha = vision_meta.get('projector_sha256')
        if not mmproj.is_file():
            raise RuntimeError(f'Missing vision projector file: {mmproj}')
        if exp_bytes or exp_sha:
            with mmproj.open('rb') as stream:
                if (exp_bytes and mmproj.stat().st_size != exp_bytes) or (
                    exp_sha and hashlib.file_digest(stream, 'sha256').hexdigest() != exp_sha
                ):
                    raise RuntimeError('The vision projector does not match the configured model checksum')
        if not Path(settings['exe']).is_file() or not Path(settings['model']).is_file():
            raise RuntimeError(f'The head host ({head.get("name", "head")}) is missing the image encoder or tokenizer GGUF')
        env = os.environ.copy()
        if os.name == 'nt':
            env['PATH'] = head['runtime_dir'] + os.pathsep + env.get('PATH', '')
        else:
            existing = env.get('LD_LIBRARY_PATH', '')
            env['LD_LIBRARY_PATH'] = head['runtime_dir'] + (os.pathsep + existing if existing else '')
        vision = Vision(settings | {'gpu': False, 'elastic': True}, env=env, lazy=True)

    cluster = Cluster(config, base_dir=config_path.parent)
    state_path = args.config.with_name('tunnel-service.json')
    marker = args.config.with_name(f'tunnel-stop-{cluster.folder.name}')
    httpd = service = None

    def state(phase, **data):
        temporary = state_path.with_name(f'{state_path.name}.{os.getpid()}.tmp')
        tc.write_json(temporary, {
            'state': phase, 'pid': os.getpid(), 'run_id': cluster.folder.name,
            'log_dir': str(cluster.folder), 'model_id': model_id, 'cut': cut, 'layers': layers,
            'context': config['context'], 'prefill_batch': prefill_batch,
            'drafting': drafting, 'vision': vision is not None,
            'head_experts': placement['head'][1], 'tail_experts': placement['tail'][1],
            'head_ram_gib': placement['head'][2], 'tail_ram_gib': placement['tail'][2],
            **data,
        })
        temporary.replace(state_path)

    OUTPUT.mkdir(parents=True, exist_ok=True)
    with (OUTPUT / '.dual-q8.lock').open('a+b') as lock:
        failure = None
        try:
            _acquire_instance_lock(lock)
        except OSError as error:
            if vision:
                vision.shutdown()
            raise RuntimeError('A resident Strata Tunnel instance is already running') from error
        try:
            state('loading')
            print(f'Model: {model_id} ({model_info["format"]}, {layers} layers, cut {cut}/{layers - cut})', flush=True)
            print(f'Context: {config["context"]} (KV {config["kv_format"]}, GPU window {config["kv_resident"]})', flush=True)
            print(f'Prefill batch: {prefill_batch or "serial"}', flush=True)
            print(f'Vision: {"on" if vision else "off"}', flush=True)
            print(f'Text drafting: {drafting}', flush=True)
            for role, (slots, fixed, gib) in placement.items():
                print(f'{role}: {fixed} GPU experts (cache cap {slots}), {gib} GiB expert RAM budget', flush=True)
            cluster.start()
            eos_ids = {vocab[tok] for tok in ('<|im_end|>', '<|endoftext|>') if tok in vocab}
            if not eos_ids:
                raise RuntimeError('Tokenizer vocabulary is missing standard EOS tokens (<|im_end|>, <|endoftext|>)')
            engine = DualEngine(cluster, eos_ids, HOLD_KEY, vision is not None)

            class TunnelService(Service):
                def metrics(self, all_requests=False):
                    snap = super().metrics(all_requests=all_requests)
                    extras = list(engine.history_extra)
                    reqs = snap.get('requests')
                    if isinstance(reqs, list) and extras:
                        # /metrics lists newest request first; history_extra appends oldest->newest
                        enriched = []
                        rev_extras = list(reversed(extras))
                        for idx, item in enumerate(reqs):
                            if isinstance(item, dict) and idx < len(rev_extras):
                                extra = rev_extras[idx]
                                item = {
                                    **item,
                                    'peer_wait_ms': extra['peer_wait_ms'],
                                    'adapt_blocked_ms': extra['adapt_blocked_ms'],
                                    'ms_per_window': extra['ms_per_window'],
                                    'avg_unique_experts_per_layer': extra['avg_unique_experts_per_layer'],
                                    'tokens_per_window': extra['tokens_per_window'],
                                    'accept_rate': extra['accept_rate'],
                                    'tunnel_stages': {'head': extra['head'], 'tail': extra['tail']},
                                }
                            enriched.append(item)
                        snap['requests'] = enriched
                        snap['tunnel'] = {
                            'cut': cut, 'layers': layers,
                            'last_request': extras[-1],
                        }
                    return snap

            service = TunnelService(engine, tokenizer, template, model_id, vision, sampling_defaults={'temperature': 0})
            service.shared = {'max_tokens': DEFAULT_OUTPUT, 'temperature': 0}
            service.reasoning_budget_configured = True
            service.reasoning_budget_tokens = max(0, int(args.thinking_budget))
            service.offline = True
            service.max_queue = 1
            service.gpu_index = 0
            service.terminal_topology_mode = f'two hosts, {cut}/{layers - cut} split'
            if service.reasoning_budget_tokens > 0:
                print(f'Thinking budget: {service.reasoning_budget_tokens} tokens (default cap)', flush=True)
            httpd = serve(service, host='127.0.0.1', port=args.port)
            state('ready', head_pid=cluster.head.pid, tail_pid=cluster.tail_pid)
            print(f'Dual API ready at http://127.0.0.1:{httpd.server_address[1]}/v1', flush=True)
            while cluster.alive() and not marker.exists():
                time.sleep(0.5)
            if not marker.exists():
                raise RuntimeError('A resident worker exited. Check the service logs.')
            state('stopping')
            with service.admission_changed:
                service.draining = True
                while service.admission_reserved and cluster.alive():
                    service.admission_changed.wait(timeout=1)
        except KeyboardInterrupt:
            state('stopping')
        except Exception as error:
            failure = str(error)
            raise
        finally:
            if httpd:
                httpd.shutdown()
                httpd.server_close()
            cluster.close()
            if vision:
                vision.shutdown()
            marker.unlink(missing_ok=True)
            if failure:
                state('failed', error=failure)
            else:
                state('stopped')


if __name__ == '__main__':
    main()
