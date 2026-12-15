"""Shared configuration, model inspection, CUDA 13 checks, and placement solver for Strata Tunnel."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import platform as py_platform
import re
import shutil
import struct
import subprocess
import sys


PROJECT = Path(__file__).resolve().parent
MIN_CUDA_MAJOR = 13

# Legacy pinned Qwen3.8-Flash-Next UD-Q4_K_XL v31 defaults (preserved for v0.1.0 configs).
LEGACY_REVISION = 'f5d175de2cf7f720d45d6064019a81fcf056e986'
LEGACY_RANKING_SHA256 = '8f59b4aa8873209dff11c11e37bcda9529a1335b724a1afeea37bf6388975baf'
LEGACY_PLE_BYTES = 54_400_261_312
LEGACY_PLE_SHA256 = 'e3d76a2747c1fe53e3420d1bb7fd9593aafd03035fee4926317db80ad5c5296a'
LEGACY_PROJECTOR_BYTES = 907_542_944
LEGACY_PROJECTOR_SHA256 = '2e788f8c511d8093c7b43cb87b2fd7e14228340318057f8fb20c86df2efe2355'
LEGACY_MODEL_ID = 'qwen3.8-flash-next-q4-k-xl-v31-q8-0-dual-vision'
LEGACY_CUT = 31
LEGACY_PLACEMENT = {'head': (1500, 1880, 44), 'tail': (1700, 2150, 22)}
LEGACY_WIDE_PREFILL_PLACEMENT = {'head': (1500, 1280, 44), 'tail': (1700, 2112, 22)}

DEFAULT_CONTEXT = 131_072
DEFAULT_KV_FORMAT = 'k8v4'
DEFAULT_KV_RESIDENT = 32_768
DEFAULT_VRAM_RESERVE_MIB = 640
DEFAULT_RAM_HEADROOM_GIB = 5
DEFAULT_DRAFT_TAPS = '5,15,25,35,45'
DEFAULT_IMAGE_PAD = 248056
DEFAULT_LAYERS = 48
DEFAULT_EXPERTS_PER_LAYER = 512
DEFAULT_QSA_INTERVAL = 4
DEFAULT_HC = 4
DEFAULT_N_EMBD = 2560
MAX_PREFILL_BATCH = 2048

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024

# GGML block size (elements) and type size (bytes) for estimating native projection VRAM from GGUF/pack metadata.
GGML_QUANT_BPE = {
    0: 4.0,           # F32
    1: 2.0,           # F16
    2: 18 / 32,       # Q4_0
    3: 20 / 32,       # Q4_1
    6: 22 / 32,       # Q5_0
    7: 24 / 32,       # Q5_1
    8: 34 / 32,       # Q8_0
    12: 144 / 256,    # Q4_K
    13: 176 / 256,    # Q5_K
    14: 210 / 256,    # Q6_K
    15: 292 / 256,    # Q8_K
    18: 110 / 256,    # IQ3_XXS (approx)
    20: 136 / 256,    # IQ4_XS
    22: 110 / 256,    # IQ3_S
    23: 144 / 256,    # IQ4_NL
    30: 2.0,          # BF16
}


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def current_platform():
    return 'windows' if os.name == 'nt' else 'linux'


def normalize_platform(value, default='windows'):
    if not value:
        return default
    lowered = str(value).strip().lower()
    if lowered in ('win', 'win32', 'windows', 'nt'):
        return 'windows'
    if lowered in ('linux', 'posix', 'unix'):
        return 'linux'
    raise ValueError(f'Unsupported host platform: {value!r} (expected windows or linux)')


def checked(argv, timeout, *, input_text=None):
    result = subprocess.run(
        argv, input=input_text, capture_output=True, encoding='utf-8', errors='replace', timeout=timeout,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if result.returncode:
        raise RuntimeError((result.stderr.strip() or result.stdout.strip())[-3500:])
    return result.stdout.strip()


def ps_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def sh_literal(value):
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def resolve_path(value, base=None):
    if value is None:
        return None
    path = Path(value)
    if not path.is_absolute() and base is not None:
        return (Path(base) / path).resolve()
    return path


def ssh_executables():
    if os.name == 'nt':
        folder = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'System32/OpenSSH'
        ssh_exe = folder / 'ssh.exe'
        sftp_exe = folder / 'sftp.exe'
        if ssh_exe.is_file() and sftp_exe.is_file():
            return ssh_exe, sftp_exe
    ssh_bin = shutil.which('ssh')
    sftp_bin = shutil.which('sftp')
    if not ssh_bin or not sftp_bin:
        raise RuntimeError('OpenSSH client (ssh/sftp) was not found on this machine')
    return Path(ssh_bin), Path(sftp_bin)


def ssh_connection(connection):
    host = str(ipaddress.IPv4Address(connection['host']))
    user = connection['user']
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', user):
        raise ValueError('Invalid worker account name')
    port = int(connection.get('port', 22))
    if not 1 <= port <= 65535:
        raise ValueError('Invalid SSH port')
    ssh_exe, sftp_exe = ssh_executables()
    flags = [
        '-i', str(connection['identityFile']),
        '-o', 'UserKnownHostsFile=' + str(connection['knownHostsFile']),
        '-o', 'StrictHostKeyChecking=yes',
        '-o', 'HostKeyAlgorithms=ssh-ed25519',
        '-o', 'IdentitiesOnly=yes',
        '-o', 'BatchMode=yes',
        '-o', 'ForwardAgent=no',
        '-o', 'ConnectTimeout=5',
        '-o', 'ConnectionAttempts=1',
    ]
    ssh_flags = [*flags, '-p', str(port)] if port != 22 else list(flags)
    sftp_flags = [*flags, '-P', str(port)] if port != 22 else list(flags)
    return ssh_exe, sftp_exe, ssh_flags, sftp_flags, f'{user}@{host}'


def remote_ps_command(code):
    script = "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';" + code
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    return ['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded]


def remote_sh_command(code):
    return ['sh', '-lc', sh_literal(code)]


def remote_exec(connection, code, *, host_platform='windows', timeout=15):
    ssh_exe, _, ssh_flags, _, target = ssh_connection(connection)
    plat = normalize_platform(host_platform)
    if plat == 'windows':
        cmd = remote_ps_command(code)
        # Windows sshd/cmd.exe enforces an ~8191-char command line limit; stream longer scripts over stdin.
        if len(cmd[-1]) > 4000:
            bootstrap = remote_ps_command(
                "[Console]::InputEncoding=[Text.UTF8Encoding]::new($false);"
                "Invoke-Expression ([Console]::In.ReadToEnd())"
            )
            payload = "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';\n" + code + "\n"
            return checked([str(ssh_exe), '-T', *ssh_flags, target, *bootstrap], timeout, input_text=payload)
        return checked([str(ssh_exe), '-n', '-T', *ssh_flags, target, *cmd], timeout)
    if len(code) > 4000:
        return checked([str(ssh_exe), '-T', *ssh_flags, target, 'sh', '-s'], timeout, input_text=code + '\n')
    return checked([str(ssh_exe), '-n', '-T', *ssh_flags, target, *remote_sh_command(code)], timeout)


def local_memory_bytes():
    if os.name == 'nt':
        class MemoryStatus(ctypes.Structure):
            _fields_ = [('length', wintypes.DWORD), ('load', wintypes.DWORD)] + [
                (key, ctypes.c_uint64) for key in (
                    'total', 'available', 'page_total', 'page_available',
                    'virtual_total', 'virtual_available', 'virtual_extended',
                )
            ]
        mem = MemoryStatus()
        mem.length = ctypes.sizeof(mem)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            return None
        return {'total_bytes': int(mem.total), 'free_bytes': int(mem.available)}
    try:
        info = {}
        for line in Path('/proc/meminfo').read_text(encoding='utf-8').splitlines():
            key, _, rest = line.partition(':')
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                info[key] = int(parts[0]) * 1024
        if 'MemTotal' in info and ('MemAvailable' in info or 'MemFree' in info):
            return {
                'total_bytes': info['MemTotal'],
                'free_bytes': info.get('MemAvailable', info['MemFree']),
            }
    except OSError:
        return None
    return None


def parse_cuda_version_from_nvidia_smi(text):
    match = re.search(r'CUDA(?:\s+UMD)?\s+Version:\s*(\d+)\.(\d+)', text or '')
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def compute_cap_to_sm(cap_text):
    if not cap_text:
        return None
    cleaned = str(cap_text).strip().replace('.', '')
    if cleaned.isdigit():
        return f'sm{cleaned}'
    return None


def local_gpu_info(index=0):
    try:
        query = checked([
            'nvidia-smi', '-i', str(index),
            '--query-gpu=name,compute_cap,driver_version,memory.total,memory.free,memory.used',
            '--format=csv,noheader,nounits',
        ], 5)
        banner = checked(['nvidia-smi'], 5)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    line = next((row.strip() for row in query.splitlines() if row.strip()), '')
    parts = [item.strip() for item in line.split(',')]
    if len(parts) < 6:
        return None
    cuda_ver = parse_cuda_version_from_nvidia_smi(banner)
    return {
        'name': parts[0],
        'compute_cap': parts[1],
        'sm': compute_cap_to_sm(parts[1]),
        'driver_version': parts[2],
        'cuda_version': f'{cuda_ver[0]}.{cuda_ver[1]}' if cuda_ver else None,
        'cuda_major': cuda_ver[0] if cuda_ver else None,
        'vram_total_mib': int(float(parts[3])),
        'vram_free_mib': int(float(parts[4])),
        'vram_used_mib': int(float(parts[5])),
    }


def check_cuda_runtime_dir(runtime_dir, *, host_platform='windows', min_major=MIN_CUDA_MAJOR):
    """Inspect a local CUDA runtime directory for CUDA >= min_major cuBLAS libraries."""
    plat = normalize_platform(host_platform)
    folder = Path(runtime_dir)
    if not folder.is_dir():
        return {
            'ok': False,
            'path': str(folder),
            'reason': f'Directory does not exist: {folder}',
            'found': [],
            'detected_major': None,
        }
    entries = {p.name.lower(): p.name for p in folder.iterdir() if p.is_file()}
    if plat == 'windows':
        cublas_re = re.compile(r'^cublas64_(\d+)\.dll$')
        cublaslt_re = re.compile(r'^cublaslt64_(\d+)\.dll$')
    else:
        cublas_re = re.compile(r'^libcublas\.so\.(\d+)(?:\..*)?$')
        cublaslt_re = re.compile(r'^libcublaslt\.so\.(\d+)(?:\..*)?$')
    cb_majors = {}
    lt_majors = {}
    for low, orig in entries.items():
        if m := cublas_re.match(low):
            cb_majors[int(m.group(1))] = orig
        if m := cublaslt_re.match(low):
            lt_majors[int(m.group(1))] = orig
    paired = sorted(set(cb_majors) & set(lt_majors), reverse=True)
    qualifying = [ver for ver in paired if ver >= min_major]
    if qualifying:
        ver = qualifying[0]
        return {
            'ok': True,
            'path': str(folder),
            'detected_major': ver,
            'found': [cb_majors[ver], lt_majors[ver]],
            'reason': f'Found CUDA {ver} cuBLAS runtime ({cb_majors[ver]}, {lt_majors[ver]})',
        }
    if paired:
        ver = paired[0]
        return {
            'ok': False,
            'path': str(folder),
            'detected_major': ver,
            'found': [cb_majors[ver], lt_majors[ver]],
            'reason': f'Found CUDA {ver} runtime, but Strata Tunnel requires CUDA >= {min_major}',
        }
    expected = f'cublas64_{min_major}.dll and cublasLt64_{min_major}.dll' if plat == 'windows' else f'libcublas.so.{min_major} and libcublasLt.so.{min_major}'
    return {
        'ok': False,
        'path': str(folder),
        'detected_major': None,
        'found': sorted(cb_majors.values()) + sorted(lt_majors.values()),
        'reason': f'Missing {expected} in {folder}',
    }


def discover_local_cuda_runtime_dirs(min_major=MIN_CUDA_MAJOR):
    """Return candidate local directories containing CUDA >= min_major cuBLAS DLLs/SOs."""
    plat = current_platform()
    candidates = []
    if env_cuda := os.environ.get('CUDA_PATH'):
        base = Path(env_cuda)
        candidates.extend([base / 'bin/x64', base / 'bin', base / 'lib64', base / 'targets/x86_64-linux/lib'])
    for item in os.environ.get('PATH', '').split(os.pathsep):
        if item:
            candidates.append(Path(item))
    if plat == 'windows':
        cuda_root = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'NVIDIA GPU Computing Toolkit/CUDA'
        if cuda_root.is_dir():
            for child in sorted(cuda_root.iterdir(), reverse=True):
                candidates.extend([child / 'bin/x64', child / 'bin'])
        for root in (Path('C:/CUDA/bin/x64'), Path('C:/CUDA/bin')):
            candidates.append(root)
    else:
        for base in (Path('/usr/local/cuda/lib64'), Path('/usr/lib/x86_64-linux-gnu')):
            candidates.append(base)
        for child in sorted(Path('/usr/local').glob('cuda-*'), reverse=True):
            candidates.append(child / 'lib64')
    seen = set()
    hits = []
    for folder in candidates:
        try:
            key = str(folder.resolve()).lower()
        except OSError:
            continue
        if key in seen or not folder.is_dir():
            continue
        seen.add(key)
        check = check_cuda_runtime_dir(folder, host_platform=plat, min_major=min_major)
        if check['ok']:
            hits.append(check)
    return hits


def read_expert_profile(path, *, layers=None, experts_per_layer=None, expected_sha256=None):
    """Read a Strata STRP v1 expert ranking profile; validates header and optionally pins dimensions/hash."""
    file_path = Path(path)
    data = file_path.read_bytes()
    actual_sha = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and actual_sha != expected_sha256:
        raise ValueError(f'Expert profile differs from the expected SHA-256: {file_path}')
    if len(data) < 24:
        raise ValueError(f'Incomplete expert profile: {file_path}')
    magic, version, p_layers, p_experts, slots, count = struct.unpack_from('<4s5I', data)
    if magic != b'STRP' or version != 1:
        raise ValueError(f'Invalid expert profile header: {file_path}')
    if layers is not None and p_layers != layers:
        raise ValueError(f'Expert profile layers ({p_layers}) differ from model layers ({layers}): {file_path}')
    if experts_per_layer is not None and p_experts != experts_per_layer:
        raise ValueError(f'Expert profile experts/layer ({p_experts}) differ from model ({experts_per_layer}): {file_path}')
    ranked_end = 24 + 4 * count
    if not 0 < count <= slots or len(data) not in (ranked_end, ranked_end + 4 * p_layers * p_experts):
        raise ValueError(f'Invalid expert profile length/counts: {file_path}')
    pairs = list(struct.iter_unpack('<HH', data[24:ranked_end]))
    if len(set(pairs)) != count or any(layer >= p_layers or expert >= p_experts for layer, expert in pairs):
        raise ValueError(f'Duplicate or out-of-range pair in expert profile: {file_path}')
    return {
        'layers': p_layers,
        'experts_per_layer': p_experts,
        'slots': slots,
        'count': count,
        'sha256': actual_sha,
        'pairs': pairs,
    }


def _inspect_gguf_projection_bytes(gguf_dir, layers):
    """Read lightweight GGUF v2/v3 headers to measure exact per-layer non-expert projection & lm_head bytes."""
    per_layer = {}
    lm_head_bytes = 0
    token_embd_bytes = 0
    found_any = False
    if not gguf_dir.is_dir():
        return None
    for shard in sorted(gguf_dir.glob('*.gguf')):
        try:
            with shard.open('rb') as stream:
                header = stream.read(24)
                if len(header) < 24 or header[:4] != b'GGUF':
                    continue
                version, tensor_count, kv_count = struct.unpack('<IQQ', header[4:24])
                if version not in (2, 3) or tensor_count > 100_000 or kv_count > 50_000:
                    continue

                def read_str():
                    raw_len = stream.read(8)
                    if len(raw_len) < 8:
                        raise EOFError
                    length = struct.unpack('<Q', raw_len)[0]
                    if length > 16 * 1024 * 1024:
                        raise ValueError('String too large')
                    return stream.read(length).decode('utf-8', errors='replace')

                def skip_val(vtype):
                    fixed = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
                    if vtype in fixed:
                        stream.seek(fixed[vtype], os.SEEK_CUR)
                    elif vtype == 8:
                        read_str()
                    elif vtype == 9:
                        elem_type, count = struct.unpack('<IQ', stream.read(12))
                        if elem_type in fixed:
                            stream.seek(fixed[elem_type] * count, os.SEEK_CUR)
                        else:
                            for _ in range(count):
                                skip_val(elem_type)
                    else:
                        raise ValueError(f'Unknown GGUF metadata type {vtype}')

                for _ in range(kv_count):
                    read_str()
                    vtype = struct.unpack('<I', stream.read(4))[0]
                    skip_val(vtype)

                for _ in range(tensor_count):
                    name = read_str()
                    ndims = struct.unpack('<I', stream.read(4))[0]
                    dims = struct.unpack(f'<{ndims}Q', stream.read(8 * ndims))
                    qtype, _offset = struct.unpack('<IQ', stream.read(12))
                    elems = 1
                    for d in dims:
                        elems *= d
                    bpe = GGML_QUANT_BPE.get(qtype, 1.0)
                    est_bytes = int(math.ceil(elems * bpe))
                    if name == 'output.weight':
                        lm_head_bytes = est_bytes
                        found_any = True
                    elif name == 'token_embd.weight':
                        token_embd_bytes = est_bytes
                        found_any = True
                    elif m := re.match(r'^blk\.(\d+)\.(.+)$', name):
                        layer = int(m.group(1))
                        suffix = m.group(2)
                        if '_exps.' in suffix or 'ple' in suffix.lower():
                            continue
                        per_layer[layer] = per_layer.get(layer, 0) + est_bytes
                        found_any = True
        except (OSError, EOFError, ValueError, struct.error):
            continue
    if not found_any:
        return None
    return {
        'per_layer_proj_bytes': {l: per_layer.get(l, 0) for l in range(layers)},
        'lm_head_bytes': lm_head_bytes,
        'token_embd_bytes': token_embd_bytes,
    }


def _slug_model_id(name, ple_enabled=False, vision_enabled=False):
    slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    if ple_enabled and 'ple' not in slug and 'q8-0' not in slug:
        slug += '-ple'
    slug += '-dual'
    if vision_enabled:
        slug += '-vision'
    return slug


def inspect_model(model_root, *, model_cfg=None, ple_table=None):
    """Inspect a Strata native pack directory or Basalt model directory/file into normalized metadata."""
    cfg = dict(model_cfg or {})
    root = Path(model_root) if model_root else None
    fmt = cfg.get('format') or cfg.get('backend')

    # Detect Basalt container (.basalt file or directory with .basalt + conversion-receipt.json)
    basalt_file = None
    if root is not None:
        if root.is_file() and root.suffix.lower() == '.basalt':
            basalt_file = root
            root_dir = root.parent
            fmt = fmt or 'basalt'
        elif root.is_dir():
            root_dir = root
            basalt_candidates = sorted(root.glob('*.basalt'))
            has_basalt_receipt = (root / 'conversion-receipt.json').is_file()
            if fmt == 'basalt' or ((basalt_candidates or has_basalt_receipt) and not (root / 'pack/native_experts.txt').is_file()):
                basalt_file = basalt_candidates[0] if basalt_candidates else None
                fmt = fmt or 'basalt'
        else:
            root_dir = root
    else:
        root_dir = None

    fmt = fmt or 'strata-pack'
    info = {
        'format': fmt,
        'root': str(root) if root else None,
        'basalt_file': str(basalt_file) if basalt_file else None,
        'name': root.stem if basalt_file else (root.name if root else 'qwen3.8-flash-next'),
        'revision': cfg.get('revision'),
        'shards': cfg.get('shards'),
        'layers': int(cfg.get('layers', DEFAULT_LAYERS)),
        'experts_per_layer': int(cfg.get('experts_per_layer', DEFAULT_EXPERTS_PER_LAYER)),
        'qsa_interval': int(cfg.get('qsa_interval', DEFAULT_QSA_INTERVAL)),
        'hc': int(cfg.get('hc', DEFAULT_HC)),
        'n_embd': int(cfg.get('n_embd', DEFAULT_N_EMBD)),
        'layer_blob_bytes': {},
        'max_blob_bytes': 0,
        'total_expert_bytes': 0,
        'global_dense_bytes': 13 * MIB,
        'per_layer_dense_bytes': {},
        'per_layer_proj_bytes': {},
        'lm_head_bytes': 644 * MIB,
        'token_embd_bytes': 644 * MIB,
        'has_pack': False,
        'has_receipt': False,
        'has_tokenizer': False,
        'is_legacy_q4_v31': False,
    }

    if fmt == 'basalt' and root_dir is not None:
        receipt_path = root_dir / 'conversion-receipt.json'
        if receipt_path.is_file():
            receipt = read_json(receipt_path)
            info['has_receipt'] = True
            sections = receipt.get('sections', {})
            exp_bytes = int(sections.get('experts', {}).get('bytes', 0))
            dense_bytes = int(sections.get('dense', {}).get('bytes', 0))
            if exp_bytes:
                info['total_expert_bytes'] = exp_bytes
                avg_blob = exp_bytes // max(1, info['layers'] * info['experts_per_layer'])
                info['layer_blob_bytes'] = {l: avg_blob for l in range(info['layers'])}
                info['max_blob_bytes'] = avg_blob
            if dense_bytes:
                per_l = dense_bytes // max(1, info['layers'])
                info['per_layer_dense_bytes'] = {l: per_l for l in range(info['layers'])}
            info['has_pack'] = basalt_file is not None and basalt_file.is_file()
            info['has_tokenizer'] = 'tokenizer/vocab.json' in sections
        if not info['layer_blob_bytes']:
            default_blob = 3_072_000
            info['layer_blob_bytes'] = {l: default_blob for l in range(info['layers'])}
            info['max_blob_bytes'] = default_blob
            info['total_expert_bytes'] = default_blob * info['layers'] * info['experts_per_layer']
    elif root is not None and root.is_dir():
        pack = root / 'pack'
        native_file = pack / 'native_experts.txt'
        index_file = pack / 'index.txt'
        receipt_file = root / 'pack-receipt.json'
        tok_vocab = pack / 'tokenizer/vocab.json'
        info['has_tokenizer'] = tok_vocab.is_file()

        if receipt_file.is_file():
            receipt = read_json(receipt_file)
            info['has_receipt'] = True
            info['revision'] = info['revision'] or receipt.get('revision')
            if not info['shards'] and receipt.get('shards'):
                info['shards'] = sorted(Path(s['name']).name for s in receipt['shards'])
        elif (root / 'gguf').is_dir() and not info['shards']:
            ggufs = sorted(p.name for p in (root / 'gguf').glob('*.gguf'))
            if ggufs:
                info['shards'] = ggufs

        if native_file.is_file():
            info['has_pack'] = True
            header_text = ''
            layer_blobs = {}
            for line in native_file.read_text(encoding='utf-8', errors='replace').splitlines():
                if line.startswith('#'):
                    header_text += line + '\n'
                    continue
                parts = line.split()
                if len(parts) >= 5 and parts[0].isdigit():
                    layer_blobs[int(parts[0])] = int(parts[4])
            if m := re.search(r'n_expert\s+(\d+)', header_text):
                info['experts_per_layer'] = int(cfg.get('experts_per_layer', int(m.group(1))))
            if layer_blobs:
                info['layers'] = int(cfg.get('layers', max(layer_blobs) + 1))
                info['layer_blob_bytes'] = layer_blobs
                info['max_blob_bytes'] = max(layer_blobs.values())
                info['total_expert_bytes'] = sum(layer_blobs.values()) * info['experts_per_layer']

        if index_file.is_file():
            global_dense = 0
            layer_dense = {}
            qsa_layers = set()
            for line in index_file.read_text(encoding='utf-8', errors='replace').splitlines():
                if line.startswith('#') or not line.strip():
                    continue
                parts = line.split()
                if len(parts) < 10:
                    continue
                name = parts[0]
                dense_b = int(parts[4])
                d0, d1 = int(parts[7]), int(parts[8])
                if name == 'token_embd.weight' and d0 > 0 and 'n_embd' not in cfg:
                    info['n_embd'] = d0
                elif name == 'output_hc_norm.weight' and d0 > 0 and info['n_embd'] > 0 and 'hc' not in cfg:
                    if d0 % info['n_embd'] == 0:
                        info['hc'] = d0 // info['n_embd']
                if m := re.match(r'^blk\.(\d+)\.(.+)$', name):
                    layer = int(m.group(1))
                    suffix = m.group(2)
                    layer_dense[layer] = layer_dense.get(layer, 0) + dense_b
                    if 'attn_q.' in suffix or 'attn_k.' in suffix or 'attn_q_norm' in suffix:
                        qsa_layers.add(layer)
                else:
                    global_dense += dense_b
            if global_dense:
                info['global_dense_bytes'] = global_dense
            if layer_dense:
                info['per_layer_dense_bytes'] = layer_dense
            if len(qsa_layers) >= 2 and 'qsa_interval' not in cfg:
                ordered = sorted(qsa_layers)
                step = ordered[1] - ordered[0]
                if step >= 1:
                    info['qsa_interval'] = step

        gguf_stats = _inspect_gguf_projection_bytes(root / 'gguf', info['layers'])
        if gguf_stats:
            info['per_layer_proj_bytes'] = gguf_stats['per_layer_proj_bytes']
            if gguf_stats['lm_head_bytes']:
                info['lm_head_bytes'] = gguf_stats['lm_head_bytes']
            if gguf_stats['token_embd_bytes']:
                info['token_embd_bytes'] = gguf_stats['token_embd_bytes']

    # Fill fallback estimates if model pack isn't locally present (e.g. --simulate mode)
    if not info['layer_blob_bytes']:
        avg_blob = int(cfg.get('avg_expert_blob_bytes', 3_133_952))  # ~2.99 MiB Q4_K_XL average
        info['layer_blob_bytes'] = {l: avg_blob for l in range(info['layers'])}
        info['max_blob_bytes'] = int(cfg.get('max_expert_blob_bytes', max(avg_blob, 3_993_600)))
        info['total_expert_bytes'] = avg_blob * info['layers'] * info['experts_per_layer']

    if not info['per_layer_proj_bytes']:
        # Calibrated fallback: ~76 MiB/layer for Q4_K_XL-class blobs (>= 2.8 MB), ~63 MiB/layer for IQ3-class
        avg_blob = info['total_expert_bytes'] / max(1, info['layers'] * info['experts_per_layer'])
        est_proj = int(76 * MIB if avg_blob >= 2_700_000 else 63 * MIB)
        info['per_layer_proj_bytes'] = {l: est_proj for l in range(info['layers'])}

    if not info['per_layer_dense_bytes']:
        info['per_layer_dense_bytes'] = {l: int(29.3 * MIB) for l in range(info['layers'])}

    shards = info.get('shards') or []
    info['is_legacy_q4_v31'] = (
        info['format'] == 'strata-pack'
        and info['revision'] == LEGACY_REVISION
        and len(shards) == 4
        and all('-UD-Q4_K_XL-' in name for name in shards)
    )
    info['row_bytes'] = (info['hc'] * info['n_embd'] + info['n_embd'] + info['hc']) * 4
    info['prefill_row_bytes'] = (info['hc'] * info['n_embd'] + 1) * 4

    # PLE configuration resolution
    ple_cfg = dict(cfg.get('ple') or {})
    ple_enabled = ple_cfg.get('enabled')
    if ple_enabled is None:
        ple_enabled = bool(ple_table)
    ple_verify = ple_cfg.get('verify')
    ple_bytes = ple_cfg.get('bytes')
    ple_sha256 = ple_cfg.get('sha256')
    if ple_enabled and info['is_legacy_q4_v31'] and ple_verify is None and ple_sha256 is None:
        ple_verify = 'pinned'
        ple_bytes = LEGACY_PLE_BYTES
        ple_sha256 = LEGACY_PLE_SHA256
    elif ple_enabled and ple_verify is None:
        ple_verify = 'pinned' if (ple_bytes and ple_sha256) else 'receipt_or_size'
    info['ple'] = {
        'enabled': bool(ple_enabled),
        'verify': ple_verify or 'none',
        'bytes': ple_bytes,
        'sha256': ple_sha256,
        'io': ple_cfg.get('io', 'direct'),
    }

    vision_cfg = dict(cfg.get('vision') or {})
    proj_bytes = vision_cfg.get('projector_bytes')
    proj_sha = vision_cfg.get('projector_sha256')
    if info['is_legacy_q4_v31'] and proj_bytes is None and proj_sha is None:
        proj_bytes = LEGACY_PROJECTOR_BYTES
        proj_sha = LEGACY_PROJECTOR_SHA256
    info['vision'] = {
        'image_pad_token': int(vision_cfg.get('image_pad_token', DEFAULT_IMAGE_PAD)),
        'embedding_width': int(vision_cfg.get('embedding_width', info['n_embd'])),
        'projector_bytes': proj_bytes,
        'projector_sha256': proj_sha,
    }

    profile_sha = cfg.get('profile_sha256')
    if profile_sha is None and info['is_legacy_q4_v31'] and 'model' not in cfg and cfg.get('_legacy_pin', False):
        profile_sha = LEGACY_RANKING_SHA256
    info['profile_sha256'] = profile_sha

    if cfg.get('id'):
        info['id'] = str(cfg['id'])
    elif info['is_legacy_q4_v31'] and info['ple']['sha256'] == LEGACY_PLE_SHA256:
        info['id'] = LEGACY_MODEL_ID
    else:
        info['id'] = _slug_model_id(info['name'], ple_enabled=info['ple']['enabled'], vision_enabled=False)

    return info


def estimate_stage_non_expert_vram_mib(
    model_info,
    lo,
    hi,
    *,
    role,
    context=DEFAULT_CONTEXT,
    kv_format=DEFAULT_KV_FORMAT,
    kv_resident=DEFAULT_KV_RESIDENT,
    prefill_batch=2048,
    drafting='off',
):
    """Estimate non-expert VRAM footprint (MiB) for stage [lo, hi), calibrated against 5070/3060 runs."""
    qsa_interval = max(1, int(model_info.get('qsa_interval', DEFAULT_QSA_INTERVAL)))
    n_layers = hi - lo
    qsa_count = max(1, hi // qsa_interval - lo // qsa_interval)
    gdn_count = max(0, n_layers - (hi // qsa_interval - lo // qsa_interval))

    # 1. Native projections + HC Q8 + dense pool (calibrated: Q4_K_XL 0..31 -> 147 dense + 2522 native/HC = 2669 MiB)
    proj_sum = sum(model_info['per_layer_proj_bytes'].get(l, 76 * MIB) for l in range(lo, hi))
    dense_overhead = model_info.get('global_dense_bytes', 13 * MIB) + n_layers * int(4.5 * MIB)
    weights_mib = (proj_sum + dense_overhead) / MIB

    # 2. Native lm_head (loaded on both workers in v0.2.22; ~644 MiB Q8_0 / ~497 MiB Q6_K)
    lm_head_mib = model_info.get('lm_head_bytes', 644 * MIB) / MIB

    # 3. Session state: RoPE table (n_rot/2=64 cos+sin fp32) + GDN recurrent state + QSA GPU KV window
    rope_mib = (context * 64 * 4 * 2) / MIB    # ~64 MiB at 131K
    gdn_mib = gdn_count * 4.0                  # ~4 MiB per GDN layer
    effective_gpu_kv = min(context, kv_resident) if kv_resident and kv_resident > 0 else context
    # Calibrated: Qwen3.8 k8v4 at 32,768 cells uses ~35 MiB/QSA layer (7 QSA + 24 GDN = 408.6 MiB observed)
    kv_scale = {'k8v4': 1.0, 'q8_0': 1.33, 'f16': 2.5, 'bf16': 2.5}.get(str(kv_format).lower(), 1.0)
    qsa_kv_mib = qsa_count * (effective_gpu_kv / 32_768.0) * 35.0 * kv_scale
    session_mib = rope_mib + gdn_mib + qsa_kv_mib + 8.0

    # 4. CUDA context, runtime & allocator overhead (~362 MiB observed on 5070)
    cuda_base_mib = 380.0

    # 5. Post-expert-cache runtime buffers: prefill scratch + DFlash2 (head only)
    # Calibrated from real worker logs on 5070:
    #   serial (0): ~420 MiB (verify + CUDA graphs)
    #   prefill=512: ~961 MiB
    #   prefill=2048: ~1735-1790 MiB
    #   dflash2 (head): +964 MiB standalone, ~+400 MiB incremental on top of prefill=2048 (shared workspace)
    if prefill_batch and prefill_batch > 0:
        prefill_mib = 720.0 + 0.50 * float(prefill_batch)
    else:
        prefill_mib = 420.0
    if role == 'head' and drafting == 'dflash2':
        dflash_mib = max(400.0, 964.0 - 0.275 * float(prefill_batch or 0))
    else:
        dflash_mib = 0.0

    total_mib = weights_mib + lm_head_mib + session_mib + cuda_base_mib + prefill_mib + dflash_mib
    return {
        'weights_mib': round(weights_mib, 1),
        'lm_head_mib': round(lm_head_mib, 1),
        'session_mib': round(session_mib, 1),
        'cuda_base_mib': round(cuda_base_mib, 1),
        'prefill_mib': round(prefill_mib, 1),
        'dflash_mib': round(dflash_mib, 1),
        'total_mib': round(total_mib, 1),
    }


def estimate_stage_non_expert_ram_gib(
    model_info,
    lo,
    hi,
    *,
    role,
    context=DEFAULT_CONTEXT,
    kv_format=DEFAULT_KV_FORMAT,
    kv_resident=DEFAULT_KV_RESIDENT,
    vision=False,
):
    """Estimate non-expert host RAM usage (GiB) for stage [lo, hi)."""
    qsa_interval = max(1, int(model_info.get('qsa_interval', DEFAULT_QSA_INTERVAL)))
    qsa_count = max(1, hi // qsa_interval - lo // qsa_interval)
    token_embd_gib = model_info.get('token_embd_bytes', 644 * MIB) / GIB
    kv_scale = {'k8v4': 1.0, 'q8_0': 1.33, 'f16': 2.5, 'bf16': 2.5}.get(str(kv_format).lower(), 1.0)
    # Observed: 7 QSA layers at 131K/32K -> 0.70 GiB pinned RAM (~0.10 GiB per QSA layer for 96K offloaded cells)
    offload_cells = max(0, context - kv_resident) if kv_resident and kv_resident > 0 else 0
    kv_stream_gib = qsa_count * (offload_cells / 98_304.0) * 0.10 * kv_scale
    vision_gib = 1.5 if (role == 'head' and vision) else 0.0
    runtime_misc_gib = 0.6
    return round(token_embd_gib + kv_stream_gib + vision_gib + runtime_misc_gib, 2)


def _stage_expert_sequence(model_info, lo, hi, profile_pairs=None):
    """Return ordered list of expert blob sizes (bytes) owned by [lo, hi)."""
    layer_blobs = model_info['layer_blob_bytes']
    experts_per_layer = int(model_info['experts_per_layer'])
    if profile_pairs:
        return [layer_blobs[l] for l, _ in profile_pairs if lo <= l < hi]
    # Uniform interleave fallback when profile file is not yet available
    seq = []
    for _ in range(experts_per_layer):
        for l in range(lo, hi):
            seq.append(layer_blobs[l])
    return seq


def _slot_stride(blob_bytes):
    return ((int(blob_bytes) + 255) // 256) * 256


def evaluate_cut(
    cut,
    head_hw,
    tail_hw,
    model_info,
    *,
    profile_pairs=None,
    context=DEFAULT_CONTEXT,
    kv_format=DEFAULT_KV_FORMAT,
    kv_resident=DEFAULT_KV_RESIDENT,
    prefill_batch=2048,
    drafting='off',
    vision=False,
    vram_reserve_mib=DEFAULT_VRAM_RESERVE_MIB,
    ram_headroom_gib=DEFAULT_RAM_HEADROOM_GIB,
    vram_safety_mib=260.0,
):
    """Evaluate a candidate layer cut for two hosts and compute max safe GPU experts and RAM budgets."""
    layers = int(model_info['layers'])
    if not 2 <= cut < layers:
        raise ValueError(f'cut must be between 2 and {layers - 1}')

    sides = {}
    for role, hw, lo, hi in (
        ('head', head_hw, 0, cut),
        ('tail', tail_hw, cut, layers),
    ):
        seq = _stage_expert_sequence(model_info, lo, hi, profile_pairs)
        owned = len(seq)
        total_exp_bytes = sum(seq)
        vram_est = estimate_stage_non_expert_vram_mib(
            model_info, lo, hi, role=role, context=context, kv_format=kv_format,
            kv_resident=kv_resident, prefill_batch=prefill_batch, drafting=drafting,
        )
        # Keep vram_reserve_mib + vram_safety_mib free after all allocations (including prefill/dflash/graphs)
        avail_for_experts_mib = float(hw['vram_free_mib']) - vram_est['total_mib'] - float(vram_reserve_mib) - float(vram_safety_mib)
        avail_for_experts_bytes = max(0, int(avail_for_experts_mib * MIB))

        gpu_count = 0
        gpu_bytes = 0
        for blob in seq:
            stride = _slot_stride(blob)
            if gpu_bytes + stride > avail_for_experts_bytes:
                break
            gpu_bytes += stride
            gpu_count += 1

        # Round down to a multiple of 16 when not holding 100% of owned experts for clean, stable margins
        if 16 <= gpu_count < owned:
            rounded = (gpu_count // 16) * 16
            gpu_count = rounded
            gpu_bytes = sum(_slot_stride(b) for b in seq[:gpu_count])

        ram_experts_bytes = sum(seq[gpu_count:])
        ram_experts_gib = ram_experts_bytes / GIB
        non_exp_ram_gib = estimate_stage_non_expert_ram_gib(
            model_info, lo, hi, role=role, context=context, kv_format=kv_format,
            kv_resident=kv_resident, vision=vision,
        )
        free_ram_gib = float(hw['ram_free_gib'])
        usable_ram_gib = max(0.0, free_ram_gib - non_exp_ram_gib - float(ram_headroom_gib))
        ram_margin_gib = usable_ram_gib - ram_experts_gib

        # Recommended --resident-budget-gib: ceil(needed + 1.5 GiB) capped by usable + 1 GiB, at least 1
        rec_ram_gib = max(1, int(math.ceil(ram_experts_gib + 1.5))) if ram_experts_bytes > 0 else 1
        projected_ready_free_mib = float(hw['vram_free_mib']) - vram_est['total_mib'] - (gpu_bytes / MIB)

        sides[role] = {
            'layer_range': [lo, hi],
            'layer_count': hi - lo,
            'owned_experts': owned,
            'gpu_experts': gpu_count,
            'ram_experts': owned - gpu_count,
            'gpu_experts_gib': round(gpu_bytes / GIB, 2),
            'ram_experts_gib': round(ram_experts_gib, 2),
            'total_experts_gib': round(total_exp_bytes / GIB, 2),
            'recommended_ram_gib': rec_ram_gib,
            'usable_ram_gib': round(usable_ram_gib, 2),
            'ram_margin_gib': round(ram_margin_gib, 2),
            'non_expert_ram_gib': non_exp_ram_gib,
            'non_expert_vram': vram_est,
            'projected_ready_free_vram_mib': round(projected_ready_free_mib, 0),
            'vram_ok': gpu_count >= 1 and projected_ready_free_mib >= float(vram_reserve_mib),
            'ram_ok': ram_margin_gib >= 0.0,
            'feasible': gpu_count >= 1 and projected_ready_free_mib >= float(vram_reserve_mib) and ram_margin_gib >= 0.0,
        }

    total_experts = sides['head']['owned_experts'] + sides['tail']['owned_experts']
    total_gpu_experts = sides['head']['gpu_experts'] + sides['tail']['gpu_experts']
    min_ram_margin = min(sides['head']['ram_margin_gib'], sides['tail']['ram_margin_gib'])
    head_ratio = sides['head']['ram_margin_gib'] / max(1.0, float(head_hw['ram_free_gib']))
    tail_ratio = sides['tail']['ram_margin_gib'] / max(1.0, float(tail_hw['ram_free_gib']))
    min_ram_ratio = min(head_ratio, tail_ratio)
    gpu_frac = total_gpu_experts / max(1, total_experts)

    # Prefer cuts where both hosts have >= 1.5 GiB RAM margin, maximize GPU coverage and balanced RAM headroom.
    balanced_margin = min(min_ram_margin, 6.0) / 6.0
    layer_balance = 1.0 - abs((cut / layers) - 0.5) * 0.15
    score = (balanced_margin * 2.0) + (gpu_frac * 3.0) + (min_ram_ratio * 1.5) + (layer_balance * 0.3)

    return {
        'cut': cut,
        'head': sides['head'],
        'tail': sides['tail'],
        'feasible': sides['head']['feasible'] and sides['tail']['feasible'],
        'total_gpu_experts': total_gpu_experts,
        'gpu_expert_pct': round(100.0 * gpu_frac, 1),
        'min_ram_margin_gib': round(min_ram_margin, 2),
        'score': round(score, 4),
    }


def recommend_placement(
    head_hw,
    tail_hw,
    model_info,
    *,
    profile_pairs=None,
    context=DEFAULT_CONTEXT,
    kv_format=DEFAULT_KV_FORMAT,
    kv_resident=DEFAULT_KV_RESIDENT,
    prefill_batch=2048,
    drafting='off',
    vision=False,
    vram_reserve_mib=DEFAULT_VRAM_RESERVE_MIB,
    ram_headroom_gib=DEFAULT_RAM_HEADROOM_GIB,
    forced_cut=None,
):
    """Search valid layer cuts and return the best full-residency placement (or closest diagnostic candidate)."""
    layers = int(model_info['layers'])
    cuts = [forced_cut] if forced_cut is not None else list(range(2, layers))
    evaluated = [
        evaluate_cut(
            cut, head_hw, tail_hw, model_info,
            profile_pairs=profile_pairs, context=context, kv_format=kv_format,
            kv_resident=kv_resident, prefill_batch=prefill_batch, drafting=drafting,
            vision=vision, vram_reserve_mib=vram_reserve_mib, ram_headroom_gib=ram_headroom_gib,
        )
        for cut in cuts
    ]
    feasible = [item for item in evaluated if item['feasible']]
    if feasible:
        best = max(feasible, key=lambda item: (item['score'], item['total_gpu_experts'], item['min_ram_margin_gib']))
        return {
            'feasible': True,
            'best': best,
            'feasible_cut_range': [feasible[0]['cut'], feasible[-1]['cut']],
            'feasible_count': len(feasible),
        }
    # No full-residency cut fits at this mode: return closest candidate by least deficit
    closest = max(
        evaluated,
        key=lambda item: (
            int(item['head']['vram_ok']) + int(item['tail']['vram_ok']),
            item['min_ram_margin_gib'],
            item['total_gpu_experts'],
        ),
    )
    return {
        'feasible': False,
        'best': closest,
        'feasible_cut_range': None,
        'feasible_count': 0,
    }


def resolve_tunnel_config(raw_config, *, base_dir=None, overrides=None):
    """Normalize a v1 or v2 tunnel.json config into a decoupled runtime configuration."""
    config = json.loads(json.dumps(raw_config))  # deep copy
    if overrides:
        for key, value in overrides.items():
            if value is not None:
                config[key] = value

    head = dict(config.get('head') or {})
    tail = dict(config.get('tail') or {})
    config['head'] = head
    config['tail'] = tail

    head.setdefault('name', 'Head')
    tail.setdefault('name', 'Tail')
    head['platform'] = normalize_platform(head.get('platform'), default=current_platform())
    tail['platform'] = normalize_platform(tail.get('platform'), default='windows')
    tail.setdefault('remote_dir', 'C:/Strata-Tunnel' if tail['platform'] == 'windows' else '/tmp/strata-tunnel')

    model_cfg = dict(config.get('model') or {})
    if 'model' not in config:
        model_cfg['_legacy_pin'] = True
    if config.get('backend') and 'format' not in model_cfg:
        model_cfg['format'] = config['backend']

    head_root = resolve_path(head.get('model_root'), base_dir) if head.get('model_root') else None
    model_info = inspect_model(head_root, model_cfg=model_cfg, ple_table=head.get('ple_table'))
    if config.get('model_id'):
        model_info['id'] = str(config['model_id'])
    elif config.get('vision') and not model_info['id'].endswith('-vision') and not model_cfg.get('id'):
        model_info['id'] = model_info['id'] + '-vision'

    layers = int(model_info['layers'])
    experts_per_layer = int(model_info['experts_per_layer'])

    # Resolve layer cut
    if 'cut' in config and config['cut'] is not None:
        cut = int(config['cut'])
    elif model_info['is_legacy_q4_v31']:
        cut = LEGACY_CUT
    else:
        cut = layers // 2
    if not 2 <= cut < layers:
        raise ValueError(f'cut must be an integer between 2 and {layers - 1}, got {cut}')
    config['cut'] = cut

    # Context & KV settings
    context = int(config.get('context', DEFAULT_CONTEXT))
    if context < 256:
        raise ValueError('context must be at least 256')
    config['context'] = context
    config['kv_format'] = str(config.get('kv_format', DEFAULT_KV_FORMAT))
    kv_resident = int(config.get('kv_resident', min(DEFAULT_KV_RESIDENT, context)))
    if kv_resident < 0 or kv_resident > context:
        raise ValueError(f'kv_resident ({kv_resident}) must be between 0 and context ({context})')
    config['kv_resident'] = kv_resident
    config['vram_reserve_mib'] = int(config.get('vram_reserve_mib', DEFAULT_VRAM_RESERVE_MIB))
    config['ram_headroom_gib'] = int(config.get('ram_headroom_gib', DEFAULT_RAM_HEADROOM_GIB))
    config['prefill_batch'] = int(config.get('prefill_batch', 0))
    config['drafting'] = str(config.get('drafting', 'off'))
    config['draft_conf'] = float(config.get('draft_conf', 0.7))
    config['draft_taps'] = str(config.get('draft_taps', DEFAULT_DRAFT_TAPS))
    config['spec_width'] = int(config.get('spec_width', 2 if config['drafting'] == 'dflash2' else 1))
    spec_split = config.get('spec_split')
    if spec_split is not None:
        spec_split = bool(spec_split)
    config['spec_split'] = spec_split

    # Per-host dynamic expert scheduling, PCIe DMA share, CPU thread pool, and v0.2.24 switches
    pool_default = int(config.get('pool_workers', 2))
    config['pool_workers'] = pool_default
    config['head_pool_workers'] = int(config.get('head_pool_workers', head.get('pool_workers', pool_default)))
    config['tail_pool_workers'] = int(config.get('tail_pool_workers', tail.get('pool_workers', pool_default)))
    adapt_every_default = int(config.get('adapt_every', 0))
    adapt_swaps_default = int(config.get('adapt_swaps', 64 if adapt_every_default > 0 else 0))
    config['adapt_every'] = adapt_every_default
    config['adapt_swaps'] = adapt_swaps_default
    config['head_adapt_every'] = int(config.get('head_adapt_every', head.get('adapt_every', adapt_every_default)))
    config['tail_adapt_every'] = int(config.get('tail_adapt_every', tail.get('adapt_every', adapt_every_default)))
    config['head_adapt_swaps'] = int(config.get('head_adapt_swaps', head.get('adapt_swaps', adapt_swaps_default)))
    config['tail_adapt_swaps'] = int(config.get('tail_adapt_swaps', tail.get('adapt_swaps', adapt_swaps_default)))
    pcie_default = float(config.get('pcie_frac', 0.0))
    config['pcie_frac'] = pcie_default
    config['head_pcie_frac'] = float(config.get('head_pcie_frac', head.get('pcie_frac', pcie_default)))
    config['tail_pcie_frac'] = float(config.get('tail_pcie_frac', tail.get('pcie_frac', pcie_default)))
    config['head_partial_pin_gib'] = float(config.get('head_partial_pin_gib', head.get('partial_pin_gib', 0.0)))
    config['tail_partial_pin_gib'] = float(config.get('tail_partial_pin_gib', tail.get('partial_pin_gib', 0.0)))
    config['deterministic'] = bool(config.get('deterministic', False))
    config['l2_prefetch'] = bool(config.get('l2_prefetch', False))
    config['route_prior'] = float(config.get('route_prior', 0.0) or 0.0)
    config['route_tail_skip'] = int(config.get('route_tail_skip', 0) or 0)

    if config['drafting'] not in ('off', 'dflash2'):
        raise ValueError('Resident drafting must be off or dflash2')
    if not 0.0 <= config['route_prior'] <= 10.0:
        raise ValueError('route_prior must be between 0 and 10')
    if not 0 <= config['route_tail_skip'] <= 9:
        raise ValueError('route_tail_skip must be between 0 and 9')
    if not 0.0 <= config['draft_conf'] <= 1.0:
        raise ValueError('draft_conf must be between 0 and 1')
    if config['drafting'] == 'dflash2' and not 2 <= config['spec_width'] <= 8:
        raise ValueError('spec_width must be between 2 and 8 when drafting is dflash2')
    if config['drafting'] == 'off':
        config['spec_width'] = 1
    if not (config['prefill_batch'] == 0 or 2 <= config['prefill_batch'] <= MAX_PREFILL_BATCH):
        raise ValueError(f'prefill_batch must be 0 or between 2 and {MAX_PREFILL_BATCH}')
    for key in ('head_pool_workers', 'tail_pool_workers'):
        if not 1 <= config[key] <= 128:
            raise ValueError(f'{key} must be between 1 and 128')
    for key in ('head_adapt_every', 'tail_adapt_every', 'head_adapt_swaps', 'tail_adapt_swaps'):
        if config[key] < 0 or config[key] > 4096:
            raise ValueError(f'{key} must be between 0 and 4096')
    for key in ('head_pcie_frac', 'tail_pcie_frac'):
        if not 0.0 <= config[key] <= 1.0:
            raise ValueError(f'{key} must be between 0 and 1')
    for key in ('head_partial_pin_gib', 'tail_partial_pin_gib'):
        if not 0.0 <= config[key] <= 512.0:
            raise ValueError(f'{key} must be between 0 and 512')

    # Resolve placement for head & tail (lifting the old 2600 expert ceiling!)
    wide = config['prefill_batch'] > 512 or config['drafting'] == 'dflash2'
    legacy_defaults = LEGACY_WIDE_PREFILL_PLACEMENT if wide else LEGACY_PLACEMENT
    placement = {}
    for role, lo, hi in (('head', 0, cut), ('tail', cut, layers)):
        owned = (hi - lo) * experts_per_layer
        default_cache, default_fixed, default_ram = legacy_defaults[role]
        fixed = config.get(f'{role}_experts')
        ram_gib = config.get(f'{role}_ram_gib')
        if fixed is None:
            if model_info['is_legacy_q4_v31'] and cut == LEGACY_CUT:
                fixed = default_fixed
            else:
                fixed = min(owned, default_fixed)
        if ram_gib is None:
            if model_info['is_legacy_q4_v31'] and cut == LEGACY_CUT:
                ram_gib = default_ram
            else:
                # Estimate required RAM from remaining experts + 2 GiB safety buffer
                seq = _stage_expert_sequence(model_info, lo, hi)
                rem_gib = sum(seq[min(int(fixed), len(seq)):]) / GIB
                ram_gib = max(1, int(math.ceil(rem_gib + 2.0)))
        if type(fixed) is not int or not 1 <= fixed <= owned:
            raise ValueError(f'{role}_experts must be an integer from 1 to {owned} for layers {lo}..{hi - 1}')
        if type(ram_gib) is not int or not 1 <= ram_gib < 2**34:
            raise ValueError(f'{role}_ram_gib must be a positive integer')
        slots = config.get(f'{role}_expert_slots')
        if slots is None:
            # Ensure --expert-cache budget is always >= fixed_gpu_experts so engine budget never truncates fixed count
            if model_info['is_legacy_q4_v31'] and cut == LEGACY_CUT and fixed <= default_fixed:
                slots = default_cache
            else:
                slots = max(default_cache, fixed) if fixed > default_cache else fixed
        slots = min(int(slots), owned)
        if slots < fixed and not (model_info['is_legacy_q4_v31'] and cut == LEGACY_CUT and fixed <= default_fixed):
            slots = fixed
        placement[role] = (slots, fixed, ram_gib)

    config['_resolved_model'] = model_info
    config['_resolved_placement'] = placement
    return config
