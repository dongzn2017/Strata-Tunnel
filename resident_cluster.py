"""Manage the lifetime of the two workers used by the decoupled resident Strata Tunnel API."""

import hashlib
import os
from pathlib import Path
import runpy
import subprocess
import sys
import uuid

PROJECT = Path(__file__).resolve().parent
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
import tunnel_config as tc


DUAL = runpy.run_path(str(PROJECT / 'run-qwen-dual.py'))
STAGE = runpy.run_path(str(PROJECT / 'run-qwen-tcp-stage.py'))
MAX_PREFILL_BATCH = STAGE['MAX_PREFILL_BATCH']
ENGINES = ('strata', 'strata-vision', 'strata-dsv41', 'llama-server')


def resident_placement(config):
    resolved = config if '_resolved_placement' in config else tc.resolve_tunnel_config(config)
    return resolved['_resolved_placement']


def _head_engines_running():
    if os.name == 'nt':
        shell = tc.checked(['tasklist.exe', '/FO', 'CSV', '/NH'], 15).lower()
        return any(f'"{exe}.exe"' in shell for exe in ENGINES)
    for exe in ENGINES:
        if subprocess.run(['pgrep', '-x', exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            return True
    return False


class Cluster:
    def __init__(self, config, *, base_dir=None):
        self.config = config if '_resolved_model' in config else tc.resolve_tunnel_config(config, base_dir=base_dir)
        self.model = self.config['_resolved_model']
        self.placement = self.config['_resolved_placement']
        self.cut = int(self.config['cut'])
        self.layers = int(self.model['layers'])
        self.folder = DUAL['OUTPUT'] / uuid.uuid4().hex
        self.folder.mkdir(parents=True)
        self.head = self.tail = None
        self.tail_pid = None
        self.failed = False

    def _preflight_tail(self, connection, tail, port, ple_cfg):
        plat = tail['platform']
        tail_name = tail.get('name', 'Tail')
        lock_path = tail.get('compute_lock_path', 'D:/AI/compute/state/lock.json' if plat == 'windows' else None)

        if plat == 'windows':
            quote = tc.ps_literal
            engines = ','.join(ENGINES)
            checks = [
                f"if (Get-Process -Name {engines} -ErrorAction SilentlyContinue) "
                f"{{ throw 'The tail host ({tail_name}) is already running an inference engine' }}",
                f"if (Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue) "
                f"{{ throw 'The tail layer bridge port {port} is already in use' }}",
            ]
            if lock_path:
                checks.append(
                    f"if (Test-Path -LiteralPath {quote(lock_path)}) "
                    f"{{ throw 'The tail host ({tail_name}) already has an active compute queue lock' }}"
                )
            if tail.get('ple_table') and ple_cfg.get('enabled', True) and ple_cfg.get('verify') != 'none':
                remote_table = quote(tail['ple_table'])
                if ple_cfg.get('verify') == 'pinned' and ple_cfg.get('bytes') and ple_cfg.get('sha256'):
                    checks.append(
                        f"$p={remote_table}; $i=Get-Item -LiteralPath $p; "
                        "$r=Get-Content -LiteralPath ($p+'.verified.json') -Raw | ConvertFrom-Json; "
                        f"if ($i.Length -ne {int(ple_cfg['bytes'])} -or $r.bytes -ne {int(ple_cfg['bytes'])} "
                        f"-or $r.sha256 -ne '{ple_cfg['sha256']}' -or $r.mtime_ticks -ne $i.LastWriteTimeUtc.Ticks) "
                        "{ throw 'The tail PLE table has not been verified' }"
                    )
                else:
                    checks.append(
                        f"$p={remote_table}; if (-not (Test-Path -LiteralPath $p -PathType Leaf)) "
                        "{ throw 'The tail PLE table is missing' }"
                    )
            tc.remote_exec(connection, '; '.join(checks), host_platform='windows', timeout=20)
            return

        # Linux / POSIX tail preflight (ready for Linux Strata / Basalt workers)
        checks = ['set -e']
        for exe in ENGINES:
            checks.append(f"if pgrep -x {tc.sh_literal(exe)} >/dev/null 2>&1; then echo 'Tail already running {exe}' >&2; exit 1; fi")
        if lock_path:
            checks.append(f"if [ -e {tc.sh_literal(lock_path)} ]; then echo 'Tail compute lock active' >&2; exit 1; fi")
        checks.append(
            f"python3 -c \"import socket,sys; s=socket.socket(); "
            f"s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('0.0.0.0',{int(port)})); s.close()\""
        )
        if tail.get('ple_table') and ple_cfg.get('enabled', True) and ple_cfg.get('verify') != 'none':
            checks.append(f"test -f {tc.sh_literal(tail['ple_table'])}")
        tc.remote_exec(connection, '\n'.join(checks), host_platform='linux', timeout=20)

    def start(self):
        config = self.config
        model = self.model
        head, tail = config['head'], config['tail']
        head_name = head.get('name', 'Head')
        tail_name = tail.get('name', 'Tail')
        tail_platform = tail['platform']
        cut = self.cut
        layers = self.layers
        experts_per_layer = int(model['experts_per_layer'])
        ple_cfg = model['ple']

        if model['format'] == 'basalt' and not head.get('basalt_worker_ready'):
            raise RuntimeError(
                'Basalt container detected. The decoupled config and tunnel-doctor placement support Basalt, '
                'but the Strata v0.2.22 SHM worker engine requires a native Strata pack or a Basalt-enabled worker binary '
                '(set head.basalt_worker_ready=true once using a Basalt-capable SHM worker).'
            )

        prefill_batch = int(config.get('prefill_batch', 0))
        drafting = config.get('drafting', 'off')
        if drafting not in ('off', 'dflash2'):
            raise ValueError('Resident drafting must be off or dflash2')
        placement = self.placement
        draft_common = []
        draft_head = []
        if drafting == 'dflash2':
            draft_model = Path(config['draft_model']).resolve(strict=True)
            draft_vocab = Path(config['draft_vocab']).resolve(strict=True)
            confidence = config.get('draft_conf', 0.7)
            if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
                raise ValueError('draft_conf must be a number between 0 and 1')
            draft_taps = str(config.get('draft_taps', tc.DEFAULT_DRAFT_TAPS))
            draft_common = ['--drafter', 'dflash2', '--draft-taps', draft_taps, '--draft-conf', str(confidence)]
            draft_head = ['--draft-model', str(draft_model), '--draft-vocab', str(draft_vocab)]

        DUAL['verify_table'](head.get('ple_table'), ple_cfg=ple_cfg)
        connection = tc.read_json(config['connection'])
        port = int(config['bridge_port'])
        if not 1024 <= port <= 65535:
            raise ValueError('Invalid layer bridge port')
        if _head_engines_running():
            raise RuntimeError(f'Stop the active inference engine on head ({head_name}) before starting the resident pair')
        self._preflight_tail(connection, tail, port, ple_cfg)

        profiles = DUAL['stage_profiles'](
            head['profile'], self.folder,
            cut=cut, layers=layers, experts_per_layer=experts_per_layer,
            expected_sha256=model.get('profile_sha256'),
        )
        boot = self.folder / 'model.json'
        DUAL['write_json'](boot, DUAL['make_workload'](config, [0], 1, [248046]))
        engine_name = 'strata.exe' if tail_platform == 'windows' else 'strata'
        bridge_name = 'bridge.exe' if tail_platform == 'windows' else 'bridge'
        assets = {
            'stage.py': Path(DUAL['STAGE']),
            engine_name: Path(config['tail_engine_file']),
            bridge_name: Path(config.get('tail_bridge_file') or tail.get('bridge') or head['bridge']),
            'profile.bin': profiles['tail'][0],
            'model.json': boot,
        }
        remote_dir = self.deploy(connection, assets, tail_platform=tail_platform, remote_base=tail['remote_dir'])
        ip = config.get('bridge_ip', connection['host'])
        spec_width = int(config.get('spec_width', 2 if draft_head else 1)) if draft_head else 1
        spec_split_flag = []
        if config.get('spec_split') is True:
            spec_split_flag = ['--spec-split']
        elif config.get('spec_split') is False:
            spec_split_flag = ['--no-spec-split']
        common = [
            '--run-id', self.folder.name, '--ip', ip, '--port', str(port),
            '--cut', str(cut), '--layers', str(layers), '--experts-per-layer', str(experts_per_layer),
            '--row-bytes', str(model['row_bytes']), '--prefill-row-bytes', str(model['prefill_row_bytes']),
            '--spec-width', str(spec_width), '--request-timeout', str(DUAL['TIMEOUT']),
            '--require-resident-experts', '--prefill-batch', str(prefill_batch), '--resident',
            *spec_split_flag, *draft_common,
        ]
        runs_dir = f"{tail['remote_dir'].rstrip('/')}/resident-runs"
        tail_args = [
            '-X', 'utf8', '-u', f'{remote_dir}/stage.py', 'tail', *common,
            *DUAL['stage_options'](
                tail | {'engine': f'{remote_dir}/{engine_name}', 'bridge': f'{remote_dir}/{bridge_name}',
                        'profile': f'{remote_dir}/profile.bin'},
                'tail', placement, resolved=config,
            ),
            '--workload', f'{remote_dir}/model.json', '--output-dir', runs_dir, '--resident-tail',
        ]
        ssh_exe, _, ssh_flags, _, target = tc.ssh_connection(connection)
        if tail_platform == 'windows':
            quote = tc.ps_literal
            code = "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); $python=(Get-Command python.exe).Source; "
            code += '& $python ' + ' '.join(map(quote, tail_args)) + '; exit $LASTEXITCODE'
            remote_cmd = tc.remote_ps_command(code)
        else:
            code = 'exec python3 ' + ' '.join(map(tc.sh_literal, tail_args))
            remote_cmd = tc.remote_sh_command(code)

        command = [
            str(ssh_exe), '-T', *ssh_flags,
            '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3',
            target, *remote_cmd,
        ]
        print(f'Loading tail ({tail_name}, layers {cut}..{layers - 1}) resident stage...', flush=True)
        self.tail = STAGE['Child'](command, self.folder / 'tail-ssh.log', stdin=True, history_limit=80)
        ready = self.tail.expect(r'RESIDENT_READY tail \d+', 360)
        self.tail_pid = int(ready.split()[-1])
        args = STAGE['parse_options']([
            'head', *common, *draft_head,
            *DUAL['stage_options'](head | {'profile': profiles['head'][0]}, 'head', placement, resolved=config),
            '--workload', str(boot), '--output-dir', str(DUAL['OUTPUT']),
        ])
        print(f'Loading head ({head_name}, layers 0..{cut - 1}) resident stage...', flush=True)
        self.head = STAGE['ResidentStage'](args)
        print(
            f'Resident workers ready ({cut}/{layers - cut} split): '
            f'head ({head_name}) PID {self.head.pid}, tail ({tail_name}) PID {self.tail_pid}',
            flush=True,
        )

    def deploy(self, connection, assets, *, tail_platform='windows', remote_base='C:/Strata-Tunnel'):
        import zipfile
        import tempfile

        digests = {}
        for name, file in assets.items():
            with file.open('rb') as stream:
                digests[name] = hashlib.file_digest(stream, 'sha256').hexdigest()
        version = hashlib.sha256(''.join(digests.values()).encode('ascii')).hexdigest()[:24]
        base_clean = remote_base.rstrip('/')
        destination = f'{base_clean}/resident/{version}'
        blob_cache = f'{base_clean}/resident/_blobs'
        if tail_platform == 'windows':
            quote = tc.ps_literal
            tc.remote_exec(
                connection,
                f'New-Item -ItemType Directory -Path {quote(destination)}, {quote(blob_cache)} -Force | Out-Null',
                host_platform='windows',
            )
            pending_blobs = {}
            copy_cmds = []
            for name, file in assets.items():
                path = f'{destination}/{name}'
                digest = digests[name]
                blob = f'{blob_cache}/{digest}'
                state = tc.remote_exec(
                    connection,
                    f"$p={quote(path)}; $b={quote(blob)}; "
                    f"if ((Test-Path -LiteralPath $p) -and (Get-FileHash -LiteralPath $p).Hash -eq '{digest}') {{ 'dest_ok' }} "
                    f"elseif ((Test-Path -LiteralPath $b) -and (Get-FileHash -LiteralPath $b).Hash -eq '{digest}') {{ "
                    f"Copy-Item -LiteralPath $b -Destination $p -Force; 'blob_copied' }} else {{ 'need_upload' }}",
                    host_platform='windows',
                )
                if state == 'need_upload':
                    pending_blobs.setdefault(digest, (file, blob))
                    copy_cmds.append((blob, path, digest))
            if pending_blobs:
                _, sftp_exe, _, sftp_flags, target = tc.ssh_connection(connection)
                with tempfile.TemporaryDirectory() as tmp_zip_dir:
                    batch_lines = []
                    unpack_cmds = []
                    for digest, (file, blob) in pending_blobs.items():
                        if file.stat().st_size >= 1024 * 1024:
                            zlocal = Path(tmp_zip_dir) / f'{digest[:16]}.zip'
                            with zipfile.ZipFile(zlocal, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                                zf.write(file, arcname='payload.bin')
                            zremote = f'{blob}.zip'
                            zextract = f'{blob}.unz'
                            batch_lines.append(f'put "{zlocal.as_posix()}" "{zremote}"\n')
                            unpack_cmds.append(
                                f"Remove-Item -LiteralPath {quote(zextract)} -Recurse -Force -ErrorAction SilentlyContinue; "
                                f"Expand-Archive -LiteralPath {quote(zremote)} -DestinationPath {quote(zextract)} -Force; "
                                f"Remove-Item -LiteralPath {quote(zremote)} -Force; "
                                f"$u={quote(zextract + '/payload.bin')}; "
                                f"if ((Get-FileHash -LiteralPath $u).Hash -ne '{digest}') {{ throw 'Compressed worker checksum failed' }}; "
                                f"Move-Item -LiteralPath $u -Destination {quote(blob)} -Force; "
                                f"Remove-Item -LiteralPath {quote(zextract)} -Recurse -Force -ErrorAction SilentlyContinue"
                            )
                        else:
                            part_path = f'{blob}.part'
                            batch_lines.append(f'put "{file.as_posix()}" "{part_path}"\n')
                            unpack_cmds.append(
                                f"if ((Get-FileHash -LiteralPath {quote(part_path)}).Hash -ne '{digest}') "
                                f"{{ throw 'Worker deployment checksum failed' }}; "
                                f"Move-Item -LiteralPath {quote(part_path)} -Destination {quote(blob)} -Force"
                            )
                    subprocess.run([str(sftp_exe), *sftp_flags, '-b', '-', target], input=''.join(batch_lines),
                                   text=True, encoding='utf-8', capture_output=True, timeout=180, check=True)
                    for cmd in unpack_cmds:
                        tc.remote_exec(connection, cmd, host_platform='windows', timeout=60)
                for blob, path, digest in copy_cmds:
                    tc.remote_exec(
                        connection,
                        f"Copy-Item -LiteralPath {quote(blob)} -Destination {quote(path)} -Force; "
                        f"if ((Get-FileHash -LiteralPath {quote(path)}).Hash -ne '{digest}') {{ throw 'Dest checksum failed' }}",
                        host_platform='windows',
                    )
            return destination

        # Linux / POSIX deploy
        tc.remote_exec(connection, f'mkdir -p {tc.sh_literal(destination)}', host_platform='linux')
        pending = []
        for name, file in assets.items():
            path = f'{destination}/{name}'
            digest = digests[name]
            check = f"if [ -f {tc.sh_literal(path)} ] && [ \"$(sha256sum {tc.sh_literal(path)} | awk '{{print $1}}')\" = '{digest}' ]; then echo ok; fi"
            if tc.remote_exec(connection, check, host_platform='linux') != 'ok':
                pending.append((name, file, path, digest))
        if pending:
            _, sftp_exe, _, sftp_flags, target = tc.ssh_connection(connection)
            batch = ''.join(f'put "{file.as_posix()}" "{path}.part"\n' for _, file, path, _ in pending)
            subprocess.run([str(sftp_exe), *sftp_flags, '-b', '-', target], input=batch,
                           text=True, encoding='utf-8', capture_output=True, timeout=120, check=True)
            for name, _, path, digest in pending:
                part = tc.sh_literal(path + '.part')
                dest = tc.sh_literal(path)
                chmod_cmd = f' && chmod +x {dest}' if not name.endswith(('.py', '.bin', '.json')) else ''
                tc.remote_exec(
                    connection,
                    f"set -e; [ \"$(sha256sum {part} | awk '{{print $1}}')\" = '{digest}' ] && mv -f {part} {dest}{chmod_cmd}",
                    host_platform='linux',
                )
        return destination

    def alive(self):
        return bool(not self.failed and self.head and self.head.alive() and self.tail and self.tail.process.poll() is None)

    def generate(self, work, emit, grid=None, embeddings=None):
        if not self.alive():
            raise RuntimeError('One of the resident workers is offline')
        try:
            result = self.head.generate(work, emit, grid, embeddings)
            if result['prefill_batches']:
                timing = self.tail.expect(rf"RESIDENT_PREFILL {result['request']} \d+", 30)
                result['tail_prefill_compute_ms'] = int(timing.split()[-1]) / 1000
            stats_line = self.tail.expect(rf"RESIDENT_STATS {result['request']} .*", 30)
            t_vals = list(map(int, stats_line.split()[2:]))
            (t_hits, t_look, t_off, t_ram, t_file, t_fbytes,
             t_uniq, t_calls, t_pw_us, t_ar, t_as, t_aus, t_ab_us) = t_vals
            self.tail.expect(f"RESIDENT_DONE {result['request']} {result['steps']} {result['bytes']}", 30)
        except BaseException:
            self.failed = True
            raise
        t_routed = t_look + t_off
        tail_stats = {
            'hits': t_hits, 'lookups': t_look, 'offloaded': t_off,
            'hit_rate': round(t_hits / t_look, 4) if t_look else None,
            'pcie_share': round(t_off / t_routed, 4) if t_routed else None,
            'ram_blobs': t_ram, 'file_blobs': t_file, 'file_mb': round(t_fbytes / 1e6, 3),
            'unique_experts': t_uniq, 'layer_calls': t_calls,
            'avg_unique_experts_per_layer': round(t_uniq / t_calls, 2) if t_calls else None,
            'peer_wait_ms': round(t_pw_us / 1000, 2),
            'adapt_rounds': t_ar, 'adapt_swaps': t_as,
            'adapt_ms': round(t_aus / 1000, 2), 'adapt_blocked_ms': round(t_ab_us / 1000, 2),
        }
        hs = result.get('head_stats') or {}
        c_hits = int(hs.get('hits', 0)) + t_hits
        c_look = int(hs.get('lookups', 0)) + t_look
        c_off = int(hs.get('offloaded', 0)) + t_off
        c_ram = int(hs.get('ram_blobs', 0)) + t_ram
        c_file = int(hs.get('file_blobs', 0)) + t_file
        c_fbytes = round(float(hs.get('file_mb', 0.0)) * 1e6) + t_fbytes
        c_uniq = int(hs.get('unique_experts', 0)) + t_uniq
        c_calls = int(hs.get('layer_calls', 0)) + t_calls
        c_routed = c_look + c_off
        offered = int(result.get('draft_offered') or 0)
        accepted = int(result.get('draft_accepted') or 0)
        result.update(
            head_pid=self.head.pid, tail_pid=self.tail_pid,
            expert_file_bytes=c_fbytes,
            hits=c_hits, lookups=c_look, offloaded=c_off,
            hit_rate=round(c_hits / c_look, 4) if c_look else None,
            pcie_share=round(c_off / c_routed, 4) if c_routed else None,
            ram_blobs=c_ram, file_blobs=c_file, file_mb=round(c_fbytes / 1e6, 3),
            accept_rate=round(accepted / offered, 4) if offered else None,
            peer_wait_ms=round(float(hs.get('peer_wait_ms', 0.0)) + tail_stats['peer_wait_ms'], 2),
            head_peer_wait_ms=hs.get('peer_wait_ms'), tail_peer_wait_ms=tail_stats['peer_wait_ms'],
            adapt_blocked_ms=round(float(hs.get('adapt_blocked_ms', 0.0)) + tail_stats['adapt_blocked_ms'], 2),
            head_adapt_blocked_ms=hs.get('adapt_blocked_ms'), tail_adapt_blocked_ms=tail_stats['adapt_blocked_ms'],
            avg_unique_experts_per_layer=round(c_uniq / c_calls, 2) if c_calls else None,
            tail_stats=tail_stats,
        )
        DUAL['write_json'](self.folder / f"request-{result['request']}.json", result)
        return result

    def close(self):
        if self.head:
            self.head.close()
        if self.tail:
            try:
                self.tail.process.stdin.close()
                self.tail.wait(8)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            finally:
                self.tail.close()
