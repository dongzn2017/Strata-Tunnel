"""Launch a dual-host Strata Tunnel request across two CUDA hosts."""

import argparse
import base64
import csv
import hashlib
import ipaddress
import json
try:
    import msvcrt
except ImportError:
    msvcrt = None
import os
from pathlib import Path
import re
import runpy
import struct
import subprocess
import sys
import time
import uuid

PROJECT = Path(__file__).resolve().parent
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
import tunnel_config as tc


STAGE = PROJECT / 'run-qwen-tcp-stage.py'
OUTPUT = PROJECT / 'artifacts/qwen-tcp-relay'
REVISION = tc.LEGACY_REVISION
RANKING_SHA256 = tc.LEGACY_RANKING_SHA256
PLE_BYTES = tc.LEGACY_PLE_BYTES
PLE_SHA256 = tc.LEGACY_PLE_SHA256
CONTEXT = tc.DEFAULT_CONTEXT
TIMEOUT = 3600
CUT = tc.LEGACY_CUT
PLACEMENT = dict(tc.LEGACY_PLACEMENT)
# Reserve head VRAM for large prompt blocks. The tail needs a larger VRAM share to fit its experts in available RAM.
WIDE_PREFILL_PLACEMENT = dict(tc.LEGACY_WIDE_PREFILL_PLACEMENT)
_UNSET = object()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def checked(argv, timeout):
    result = subprocess.run(argv, capture_output=True, encoding='utf-8', errors='replace', timeout=timeout)
    if result.returncode:
        raise RuntimeError((result.stderr.strip() or result.stdout.strip())[-3500:])
    return result.stdout.strip()


def ps_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def ssh_connection(connection):
    host = str(ipaddress.IPv4Address(connection['host']))
    user = connection['user']
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', user):
        raise ValueError('Invalid worker account name')
    folder = Path(os.environ['WINDIR']) / 'System32/OpenSSH'
    flags = ['-i', connection['identityFile'], '-o', 'UserKnownHostsFile=' + connection['knownHostsFile'],
             '-o', 'StrictHostKeyChecking=yes', '-o', 'HostKeyAlgorithms=ssh-ed25519', '-o', 'IdentitiesOnly=yes',
             '-o', 'BatchMode=yes', '-o', 'ForwardAgent=no', '-o', 'ConnectTimeout=3', '-o', 'ConnectionAttempts=1']
    return folder, flags, f'{user}@{host}'


def remote_command(code):
    script = "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';" + code
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    return ['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded]


def remote(connection, code):
    folder, flags, target = ssh_connection(connection)
    return checked([str(folder / 'ssh.exe'), '-n', '-T', *flags, target, *remote_command(code)], 12)


def verify_table(path, *, ple_cfg=None):
    if not path:
        return
    if ple_cfg is not None and not ple_cfg.get('enabled', True):
        return
    table = Path(path)
    if not table.is_file():
        raise RuntimeError(f'PLE table not found: {table}')
    verify_mode = 'pinned' if ple_cfg is None else ple_cfg.get('verify', 'receipt_or_size')
    if verify_mode == 'none':
        return
    stat = table.stat()
    receipt_path = Path(str(table) + '.verified.json')
    if verify_mode == 'pinned':
        exp_bytes = PLE_BYTES if ple_cfg is None else ple_cfg.get('bytes')
        exp_sha = PLE_SHA256 if ple_cfg is None else ple_cfg.get('sha256')
        if not receipt_path.is_file():
            raise RuntimeError(f'PLE table needs verification receipt: {receipt_path}')
        receipt = read_json(receipt_path)
        if (exp_bytes and stat.st_size != exp_bytes) or (exp_bytes and receipt.get('bytes') != exp_bytes) \
                or (exp_sha and receipt.get('sha256') != exp_sha) \
                or receipt.get('mtime_ns') != stat.st_mtime_ns:
            raise RuntimeError(f'PLE table needs download and SHA256 verification: {table}')
    elif receipt_path.is_file():
        receipt = read_json(receipt_path)
        if receipt.get('bytes') != stat.st_size or (
            'mtime_ns' in receipt and receipt['mtime_ns'] != stat.st_mtime_ns
        ):
            raise RuntimeError(f'PLE table changed after verification receipt was written: {table}')


def load_tokenizer(model):
    sys.path.insert(0, str(PROJECT / 'upstream/terminal'))
    from serve.frontend import ChatTemplate
    from tools.strata_tokenizer import Tokenizer

    folder = Path(model) / 'pack/tokenizer'
    vocab = read_json(folder / 'vocab.json')
    meta = read_json(folder / 'tokenizer.json')
    tokenizer = Tokenizer(sorted(vocab, key=vocab.get), (folder / 'merges.txt').read_text('utf-8').splitlines(),
                          read_json(folder / 'token_type.json'), meta['pre'], meta['special_ids'])
    return tokenizer, vocab, ChatTemplate(folder / 'chat_template.jinja')


def make_workload(config, ids, max_tokens, eos_ids, thinking=0, close_token=None):
    resolved = config if '_resolved_model' in config else tc.resolve_tunnel_config(config)
    model_info = resolved['_resolved_model']
    model = Path(resolved['head']['model_root'])
    receipt_path = model / 'pack-receipt.json'
    shards = list(model_info.get('shards') or [])
    revision = model_info.get('revision') or ''
    if receipt_path.is_file():
        receipt = read_json(receipt_path)
        revision = revision or receipt.get('revision') or ''
        if not shards and receipt.get('shards'):
            shards = sorted(Path(shard['name']).name for shard in receipt['shards'])
    if not shards and (model / 'gguf').is_dir():
        shards = sorted(p.name for p in (model / 'gguf').glob('*.gguf'))
    if not shards:
        raise RuntimeError(f'No GGUF shards found under {model / "gguf"} or pack-receipt.json')

    context = int(resolved['context'])
    if len(ids) + max_tokens > context:
        raise ValueError(f'{len(ids)} input + {max_tokens} output tokens exceeds {context}')

    kv_format = str(resolved['kv_format'])
    kv_resident = int(resolved['kv_resident'])
    vram_reserve_mib = int(resolved['vram_reserve_mib'])
    ram_headroom_gib = int(resolved['ram_headroom_gib'])
    ple_io = str(model_info['ple'].get('io', 'direct'))

    common_args = [
        '--serve', '--pack', 'pack', '--native', shards[0], '--ple-gguf', shards[-1], '--ple-io', ple_io,
        '--expert-profile', 'expert-profile.bin', '--resident-experts', '--resident-budget-gib', '44',
        '--no-prefill-borrow', '--expert-cache', '1700', '--prefill', '64', '--max-context', str(context),
        '--kv', kv_format, '--kv-resident', str(kv_resident), '--vram-reserve-mib', str(vram_reserve_mib), '--pool-workers', '2',
        '--adapt-every', '0', '--adapt-swaps', '0', '--pcie-frac', '0', '--conversation-cache-mib', '0',
        '--spec', '2', '--suffix-draft', '0', '--lookup-max-t', '0', '--lookup-chain', '0', '--stats',
    ]

    route_prior_val = float(resolved.get('route_prior', 0.0) or 0.0)
    route_tail_skip_val = int(resolved.get('route_tail_skip', 0) or 0)
    work = {
        'status': 'workload', 'version': '0.1.75', 'model_revision': revision,
        'prompt_ids': ids, 'requested_tokens': max_tokens, 'eos_ids': sorted(eos_ids),
        'reasoning_effort': 'medium' if thinking else 'off', 'reasoning_budget_tokens': thinking,
        'common_args': common_args,
        'environment': {
            'STRATA_UNBUFFERED_LOAD': '1',
            'STRATA_ROUTE_PRIOR': f'{route_prior_val:g}' if route_prior_val > 0 else '0',
            'STRATA_VRAM_FREE': 'device',
            'STRATA_ROUTE_TAIL_SKIP': str(route_tail_skip_val) if route_tail_skip_val > 0 else '0',
            'STRATA_RESIDENT_HEADROOM_GIB': str(ram_headroom_gib), 'STRATA_RESIDENT_PIN': '1',
            'STRATA_ARENA_RAM_FALLBACK': '0', 'STRATA_ADAPT_FETCH': '0', 'STRATA_PREFILL_CPU_SHARE': '0',
        },
    }
    if resolved.get('deterministic'):
        work['environment']['STRATA_DETERMINISTIC'] = '1'
    if resolved.get('l2_prefetch'):
        work['environment']['STRATA_L2_PF'] = '1'
        work['environment']['STRATA_DF_PDL'] = '1'
    if thinking:
        work['reasoning_close_token'] = close_token
    return work


def build_workload(options, config, prompt):
    tokenizer, vocab, template = load_tokenizer(config['head']['model_root'])
    rendered = template.render([{'role': 'user', 'content': prompt}],
                               enable_thinking=options.thinking > 0, reasoning_effort='medium')
    ids = tokenizer.encode(rendered, parse_special=True)
    eos = {vocab['<|im_end|>'], vocab['<|endoftext|>']}
    if options.thinking:
        close = tokenizer.encode('</think>', parse_special=True)
        if len(close) != 1 or not rendered.endswith('<think>\n'):
            raise RuntimeError('The model template could not open a bounded thinking block')
    else:
        close = [None]
    return make_workload(config, ids, options.max_tokens, eos, options.thinking, close[0]), tokenizer


def stage_profiles(source, folder, *, cut=None, layers=None, experts_per_layer=None, expected_sha256=_UNSET):
    stage = runpy.run_path(str(STAGE))
    total_layers = int(layers if layers is not None else stage['LAYERS'])
    experts = int(experts_per_layer if experts_per_layer is not None else stage['EXPERTS_PER_LAYER'])
    split_cut = int(cut if cut is not None else CUT)
    if not 2 <= split_cut < total_layers:
        raise ValueError(f'cut must be between 2 and {total_layers - 1}')
    pin_sha = RANKING_SHA256 if expected_sha256 is _UNSET else expected_sha256
    pairs = stage['read_expert_profile'](
        Path(source), layers=total_layers, experts_per_layer=experts, expected_sha256=pin_sha,
    )
    if len(pairs) != total_layers * experts:
        raise RuntimeError('The model expert profile must rank every expert')
    profiles = {}
    for role, begin, end in (('head', 0, split_cut), ('tail', split_cut, total_layers)):
        owned = [pair for pair in pairs if begin <= pair[0] < end]
        count = len(owned)
        blob = struct.pack('<4s5I', b'STRP', 1, total_layers, experts, count, count)
        blob += b''.join(struct.pack('<HH', *pair) for pair in owned)
        ranks = [-1] * (total_layers * experts)
        for rank, (layer, expert) in enumerate(owned):
            ranks[layer * experts + expert] = rank
        blob += struct.pack(f'<{len(ranks)}i', *ranks)
        path = folder / f'{role}-profile.bin'
        path.write_bytes(blob)
        profiles[role] = (path, hashlib.sha256(blob).hexdigest())
    return profiles


def stage_options(stage, role, placement=PLACEMENT, *, resolved=None):
    budget_slots, fixed_count, ram_gib = placement[role]
    args = ['--resident-gib', str(ram_gib), '--expert-slots', str(budget_slots),
            '--fixed-gpu-experts', str(fixed_count)]
    if resolved is not None:
        args.extend([
            '--pool-workers', str(resolved.get(f'{role}_pool_workers', 2)),
            '--adapt-every', str(resolved.get(f'{role}_adapt_every', 0)),
            '--adapt-swaps', str(resolved.get(f'{role}_adapt_swaps', 0)),
            '--pcie-frac', str(resolved.get(f'{role}_pcie_frac', 0.0)),
            '--partial-pin-gib', str(resolved.get(f'{role}_partial_pin_gib', 0.0)),
        ])
    for item in ('engine', 'bridge', 'model_root', 'runtime_dir', 'profile'):
        args.extend(('--' + item.replace('_', '-'), str(stage[item])))
    if stage.get('ple_table'):
        args.extend(('--ple-table', str(stage['ple_table'])))
    return args


def run_dual(config, folder, workfile, vision_grid=None, embeddings=None, on_token=None):
    resolved = config if '_resolved_model' in config else tc.resolve_tunnel_config(config)
    model_info = resolved['_resolved_model']
    placement = resolved['_resolved_placement']
    cut = int(resolved['cut'])
    layers = int(model_info['layers'])
    experts_per_layer = int(model_info['experts_per_layer'])
    head, tail = resolved['head'], resolved['tail']
    ple_cfg = model_info['ple']
    verify_table(head.get('ple_table'), ple_cfg=ple_cfg)
    engines = {'strata', 'strata-vision', 'strata-dsv41', 'llama-server'}
    processes = csv.reader(checked(['tasklist.exe', '/FO', 'CSV', '/NH'], 15).splitlines())
    if any(Path(row[0]).stem.lower() in engines for row in processes if row):
        raise RuntimeError(f'The head host ({head.get("name", "head")}) is already running an inference engine')
    connection = read_json(resolved['connection'])
    ip = str(ipaddress.IPv4Address(resolved.get('bridge_ip', connection['host'])))
    port = int(resolved['bridge_port'])
    if not 1024 <= port <= 65535:
        raise ValueError('bridge_port must be between 1024 and 65535')
    names = ','.join(ps_literal(name) for name in sorted(engines))
    ple_check = ''
    if tail.get('ple_table') and ple_cfg.get('enabled', True) and ple_cfg.get('verify') != 'none':
        remote_table = ps_literal(tail['ple_table'])
        if ple_cfg.get('verify') == 'pinned' and ple_cfg.get('bytes') and ple_cfg.get('sha256'):
            ple_check = (
                f"$p={remote_table}; $i=Get-Item -LiteralPath $p; "
                "$r=Get-Content -LiteralPath ($p+'.verified.json') -Raw | ConvertFrom-Json; "
                f"if ($i.Length -ne {int(ple_cfg['bytes'])} -or $r.bytes -ne {int(ple_cfg['bytes'])} "
                f"-or $r.sha256 -ne '{ple_cfg['sha256']}' -or $r.mtime_ticks -ne $i.LastWriteTimeUtc.Ticks) "
                "{ throw 'The tail PLE table has not been verified' }; "
            )
        else:
            ple_check = (
                f"$p={remote_table}; if (-not (Test-Path -LiteralPath $p -PathType Leaf)) "
                "{ throw 'The tail PLE table is missing' }; "
            )
    ready = remote(connection, f"if (Get-Process -Name {names} -ErrorAction SilentlyContinue) "
                   "{ throw 'The tail host is already running an inference engine' }; "
                   + ple_check
                   + f"if (Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue) "
                   "{ throw 'The configured bridge port is in use' }; 'ready'")
    if ready != 'ready':
        raise RuntimeError('The tail host failed its table and bridge preflight')

    profiles = stage_profiles(
        head['profile'], folder, cut=cut, layers=layers, experts_per_layer=experts_per_layer,
        expected_sha256=model_info.get('profile_sha256'),
    )
    common = ['--run-id', folder.name, '--ip', ip, '--port', str(port), '--cut', str(cut),
              '--layers', str(layers), '--experts-per-layer', str(experts_per_layer),
              '--row-bytes', str(model_info['row_bytes']), '--prefill-row-bytes', str(model_info['prefill_row_bytes']),
              '--spec-width', '1', '--request-timeout', str(TIMEOUT), '--require-resident-experts']
    remote_args = ['tail', *common, *stage_options(tail | {'engine': '{input:engine}', 'bridge': '{input:bridge}',
                                                        'profile': '{input:profile}'}, 'tail', placement),
                   '--workload', '{input:workload}', '--output-dir', '{outDir}']

    def job(args, timeout):
        return json.loads(checked([resolved['node'], resolved['queue'], 'job', *args], timeout))

    inputs = {'script': STAGE, 'engine': resolved['tail_engine_file'], 'bridge': head['bridge'],
              'profile': profiles['tail'][0], 'workload': workfile}
    if vision_grid is not None:
        inputs['grid'] = vision_grid
        remote_args.extend(('--vision-grid', '{input:grid}'))
    inputs_args = [arg for name, path in inputs.items() for arg in ('--input', f'{name}={path}')]
    params = folder / 'worker-params.json'
    write_json(params, {'interpreter': 'python', 'timeoutMinutes': 70, 'args': remote_args})
    print(f'Starting tail ({tail.get("name", "tail")}) through the registered worker queue...', flush=True)
    job_id = job(['new', '--scope', 'admin', '--stage', 'EVAL', '--runner', 'script', '--agent', 'codex',
                  *inputs_args, '--params', str(params), '--submit'], 180)['jobId']
    print(f'Tail job {job_id}', flush=True)

    deadline = time.monotonic() + 330
    tail_status = ("$p=Join-Path $env:LOCALAPPDATA 'StrataTunnel/monitor/tail.json'; "
                   "if (Test-Path -LiteralPath $p) { $status=Get-Content -LiteralPath $p -Raw | ConvertFrom-Json; "
                   f"if ($status.run_id -eq '{folder.name}') {{ $status.phase }} }}")
    while time.monotonic() < deadline:
        phase = remote(connection, tail_status)
        if phase == 'ready':
            break
        if phase == 'failed':
            raise RuntimeError(f'Tail job {job_id} failed before generation. Check the worker cache log.')
        time.sleep(2)
    else:
        state = job(['status', job_id], 30)['state']
        raise RuntimeError(f'Tail did not confirm expert residency. Job {job_id} is {state}.')

    print(f'Tail verified its experts. Starting head ({head.get("name", "head")})...', flush=True)
    argv = [sys.executable, '-u', str(STAGE), 'head', *common,
            *stage_options(head | {'profile': profiles['head'][0]}, 'head', placement),
            '--workload', str(workfile), '--output-dir', str(OUTPUT)]
    if vision_grid is not None:
        argv.extend(('--vision-grid', str(vision_grid), '--vision-embeddings', str(embeddings)))
    if on_token is None:
        subprocess.run(argv, check=True, timeout=TIMEOUT + 330, stdout=subprocess.DEVNULL)
    else:
        with subprocess.Popen([*argv, '--stream-tokens'], stdout=subprocess.PIPE, text=True,
                              encoding='utf-8', errors='replace') as process:
            for line in process.stdout:
                if re.fullmatch(r'T \d+\n', line):
                    on_token(int(line[2:]))
            if process.wait():
                failure = read_json(folder / 'head/stage.json').get('error', 'The head worker failed')
                raise RuntimeError(failure)
    result = job(['watch', job_id, '--minutes', '4', '--poll', '5', '--pull'], 260)
    if result['state'] != 'verified':
        raise RuntimeError(f'Tail job {job_id} ended in state {result["state"]}')
    head_rep = read_json(folder / 'head/stage.json')
    tail_rep = read_json(Path(result['localJobDir']) / 'out' / folder.name / 'tail/stage.json')
    if (head_rep['status'] != 'complete' or tail_rep['status'] != 'complete' or head_rep['host'] == tail_rep['host']
            or head_rep['layer_range'] != [0, cut] or tail_rep['layer_range'] != [cut, layers]
            or any(head_rep[key] != tail_rep[key] for key in ('run_id', 'model_revision', 'bridge_summary'))
            or any(stage['profile_sha256'] != profiles[stage['role']][1] for stage in (head_rep, tail_rep))):
        raise RuntimeError('The two stage reports did not reconcile')
    if vision_grid is not None:
        expected = hashlib.sha256(vision_grid.read_bytes()).hexdigest()
        if head_rep.get('vision_grid_sha256') != expected or tail_rep.get('vision_grid_sha256') != expected:
            raise RuntimeError('The two stages used different vision position grids')
    report = {'status': 'complete', 'job_id': job_id, 'cut': cut, 'layers': layers,
              'ple_sha256': ple_cfg.get('sha256'), 'head': head_rep, 'tail': tail_rep}
    write_json(folder / 'relay.json', report)
    return head_rep


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--cut', type=int, help='first layer on the tail, overriding config')
    request = parser.add_mutually_exclusive_group()
    request.add_argument('--prompt-file', type=Path)
    request.add_argument('--smoke', action='store_true')
    parser.add_argument('--max-tokens', type=int, default=1024)
    parser.add_argument('--thinking', type=int, default=0, help='medium thinking token budget')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--pause', action='store_true', help='keep the launcher console open on completion')
    options = parser.parse_args()
    if options.smoke:
        options.max_tokens = 32
        prompt = '请用一句中文解释为什么海水是咸的。'
    elif options.prompt_file:
        prompt = options.prompt_file.read_text(encoding='utf-8-sig').strip()
    else:
        prompt = input('提示词 > ').strip()
    if not prompt or not 2 <= options.max_tokens <= 16_384 or not 0 <= options.thinking < options.max_tokens:
        parser.error('Enter a prompt, 2–16384 output tokens, and a thinking budget below the output limit')
    raw_config = read_json(options.config)
    config = tc.resolve_tunnel_config(raw_config, base_dir=options.config.resolve().parent, overrides={'cut': options.cut})
    model_info = config['_resolved_model']
    work, tokenizer = build_workload(options, config, prompt)
    cut = config['cut']
    layers = model_info['layers']
    print(f'{model_info["name"]} | {cut}/{layers - cut} | {len(work["prompt_ids"])} input / {options.max_tokens} max output', flush=True)
    if options.dry_run:
        return
    folder = OUTPUT / uuid.uuid4().hex
    folder.mkdir(parents=True)
    file = folder / 'workload.json'
    write_json(file, work)
    print(f'Logs: {folder}', flush=True)
    with (OUTPUT / '.dual-q8.lock').open('a+b') as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise RuntimeError('A dual-machine launch is already using this profile') from error
        head = run_dual(config, folder, file)
    output = tokenizer.decode(head['tokens']).strip()
    (folder / 'answer.txt').write_text(output + '\n', encoding='utf-8')
    print(f'\n{output}\n\n{head["generated_tokens"]} tokens | {head["decode_tokens_s"]:.2f} tok/s | '
          f'TTFT {head["ttft_ms"] / 1000:.2f} s\nReport: {folder / "relay.json"}', flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        if '--pause' not in sys.argv[1:]:
            raise
        print(f'\n{error}', file=sys.stderr, flush=True)
        sys.exit(1)
    finally:
        if '--pause' in sys.argv[1:] and sys.stdin.isatty():
            input('\n按 Enter 关闭窗口。')
