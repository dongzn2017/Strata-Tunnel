"""Unit and integration tests for decoupled Strata Tunnel config, placement, and tunnel-doctor."""

import json
from pathlib import Path
import runpy
import struct
import subprocess
import sys
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parent
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

import tunnel_config as tc
from resident_cluster import resident_placement


def make_synthetic_profile(path, layers=48, experts=512):
    pairs = [(l, e) for e in range(experts) for l in range(layers)]
    count = len(pairs)
    blob = struct.pack('<4s5I', b'STRP', 1, layers, experts, count, count)
    blob += b''.join(struct.pack('<HH', l, e) for l, e in pairs)
    ranks = [0] * count
    for idx, (l, e) in enumerate(pairs):
        ranks[l * experts + e] = idx
    blob += struct.pack(f'<{count}i', *ranks)
    path.write_bytes(blob)
    return pairs


class TunnelDecouplingTests(unittest.TestCase):
    def test_cuda_runtime_check_requires_cuda13(self):
        with tempfile.TemporaryDirectory() as tmp:
            d12 = Path(tmp) / 'cuda12'
            d12.mkdir()
            (d12 / 'cublas64_12.dll').write_bytes(b'x')
            (d12 / 'cublasLt64_12.dll').write_bytes(b'x')
            r12 = tc.check_cuda_runtime_dir(d12, host_platform='windows')
            self.assertFalse(r12['ok'])
            self.assertEqual(r12['detected_major'], 12)

            d13 = Path(tmp) / 'cuda13'
            d13.mkdir()
            (d13 / 'cublas64_13.dll').write_bytes(b'x')
            (d13 / 'cublasLt64_13.dll').write_bytes(b'x')
            r13 = tc.check_cuda_runtime_dir(d13, host_platform='windows')
            self.assertTrue(r13['ok'])
            self.assertEqual(r13['detected_major'], 13)

            d_lin = Path(tmp) / 'cuda13_linux'
            d_lin.mkdir()
            (d_lin / 'libcublas.so.13').write_bytes(b'x')
            (d_lin / 'libcublasLt.so.13.0.1').write_bytes(b'x')
            rl = tc.check_cuda_runtime_dir(d_lin, host_platform='linux')
            self.assertTrue(rl['ok'])
            self.assertEqual(rl['detected_major'], 13)

    def test_nvidia_smi_cuda_version_parser(self):
        self.assertEqual(tc.parse_cuda_version_from_nvidia_smi('| NVIDIA-SMI 580.10 Driver Version: 580.10 CUDA Version: 13.0 |'), (13, 0))
        self.assertEqual(tc.parse_cuda_version_from_nvidia_smi('| NVIDIA-SMI 621.40 KMD Version: 621.40 CUDA UMD Version: 13.5 |'), (13, 5))
        self.assertEqual(tc.parse_cuda_version_from_nvidia_smi('| CUDA Version: 12.8 |'), (12, 8))

    def test_high_vram_experts_above_old_2600_cap(self):
        cfg = {
            'connection': '.local/connection.json',
            'bridge_port': 55009,
            'cut': 24,
            'prefill_batch': 2048,
            'head_experts': 6000,
            'tail_experts': 5500,
            'head_ram_gib': 20,
            'tail_ram_gib': 20,
            'model': {'layers': 48, 'experts_per_layer': 512, 'ple': {'enabled': False}},
            'head': {'model_root': 'D:/nonexistent', 'runtime_dir': 'C:/CUDA/bin'},
            'tail': {'model_root': 'C:/nonexistent', 'runtime_dir': 'C:/CUDA/bin'},
        }
        placement = resident_placement(cfg)
        self.assertEqual(placement['head'][1], 6000)
        self.assertGreaterEqual(placement['head'][0], 6000)
        self.assertEqual(placement['tail'][1], 5500)
        self.assertGreaterEqual(placement['tail'][0], 5500)

    def test_stage_profiles_arbitrary_cut_and_geometry(self):
        dual = runpy.run_path(str(PROJECT / 'run-qwen-dual.py'))
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / 'prof.bin'
            make_synthetic_profile(src, layers=32, experts=64)
            profiles = dual['stage_profiles'](src, tmp_path, cut=20, layers=32, experts_per_layer=64, expected_sha256=None)
            h_data = tc.read_expert_profile(profiles['head'][0], layers=32, experts_per_layer=64)
            t_data = tc.read_expert_profile(profiles['tail'][0], layers=32, experts_per_layer=64)
            self.assertEqual(h_data['count'], 20 * 64)
            self.assertEqual(t_data['count'], 12 * 64)
            self.assertTrue(all(0 <= l < 20 for l, _ in h_data['pairs']))
            self.assertTrue(all(20 <= l < 32 for l, _ in t_data['pairs']))
            self.assertEqual(len(set(h_data['pairs']) | set(t_data['pairs'])), 32 * 64)

    def test_placement_solver_handles_diverse_gpu_pairs(self):
        model = tc.inspect_model(None, model_cfg={
            'layers': 48, 'experts_per_layer': 512,
            'avg_expert_blob_bytes': 3_133_952, 'max_expert_blob_bytes': 3_993_600,
        })
        # Balanced 2x 5090 -> cut near 24, >7000 experts per card
        sym = tc.recommend_placement(
            {'vram_free_mib': 31000, 'ram_free_gib': 120.0},
            {'vram_free_mib': 31000, 'ram_free_gib': 120.0},
            model, prefill_batch=2048, drafting='dflash2',
        )
        self.assertTrue(sym['feasible'])
        self.assertIn(sym['best']['cut'], (23, 24, 25))
        self.assertGreater(sym['best']['head']['gpu_experts'], 7000)
        self.assertGreater(sym['best']['tail']['gpu_experts'], 7000)

        # Reverse asymmetric: 3060 head + 4090 tail -> cut < 20
        rev = tc.recommend_placement(
            {'vram_free_mib': 11800, 'ram_free_gib': 26.0},
            {'vram_free_mib': 23000, 'ram_free_gib': 60.0},
            model, prefill_batch=2048, drafting='dflash2',
        )
        self.assertTrue(rev['feasible'])
        self.assertLess(rev['best']['cut'], 20)
        self.assertGreater(rev['best']['tail']['gpu_experts'], 4500)

        # Tiny pair -> infeasible, still returns diagnostic candidate
        tiny = tc.recommend_placement(
            {'vram_free_mib': 6000, 'ram_free_gib': 12.0},
            {'vram_free_mib': 6000, 'ram_free_gib': 12.0},
            model, prefill_batch=2048, drafting='dflash2',
        )
        self.assertFalse(tiny['feasible'])

    def test_linux_basalt_config_schema_resolution(self):
        cfg = {
            'schema_version': 2,
            'backend': 'basalt',
            'connection': '.local/connection.json',
            'bridge_port': 55009,
            'cut': 28,
            'context': 65536,
            'kv_resident': 32768,
            'prefill_batch': 1024,
            'head_experts': 3200,
            'tail_experts': 2800,
            'head_ram_gib': 30,
            'tail_ram_gib': 20,
            'model': {'id': 'basalt-qwen-iq4', 'format': 'basalt', 'layers': 48, 'experts_per_layer': 512, 'ple': {'enabled': False}},
            'head': {'name': 'Linux-5090', 'platform': 'linux', 'model_root': '/models/qwen.basalt', 'runtime_dir': '/usr/local/cuda-13.0/lib64'},
            'tail': {'name': 'Linux-4090', 'platform': 'linux', 'remote_dir': '/var/tmp/strata-tunnel', 'model_root': '/models/qwen.basalt', 'runtime_dir': '/usr/local/cuda-13.0/lib64'},
        }
        resolved = tc.resolve_tunnel_config(cfg)
        self.assertEqual(resolved['cut'], 28)
        self.assertEqual(resolved['tail']['platform'], 'linux')
        self.assertEqual(resolved['tail']['remote_dir'], '/var/tmp/strata-tunnel')
        self.assertEqual(resolved['_resolved_model']['format'], 'basalt')
        self.assertEqual(resolved['_resolved_model']['id'], 'basalt-qwen-iq4')
        self.assertFalse(resolved['_resolved_model']['ple']['enabled'])
        self.assertEqual(resolved['_resolved_placement']['head'][1], 3200)
        self.assertEqual(resolved['_resolved_placement']['tail'][1], 2800)

    def test_stage_parser_accepts_decoupled_flags(self):
        stage = runpy.run_path(str(PROJECT / 'run-qwen-tcp-stage.py'))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            dummy = p / 'f.bin'
            dummy.write_bytes(b'ok')
            d = p / 'dir'
            d.mkdir()
            opts = stage['parse_options']([
                'head', '--run-id', '0' * 32, '--port', '55009', '--cut', '20',
                '--layers', '32', '--experts-per-layer', '256',
                '--row-bytes', '32784', '--prefill-row-bytes', '24580',
                '--expert-slots', '5000', '--fixed-gpu-experts', '4800', '--resident-gib', '18',
                '--engine', str(dummy), '--bridge', str(dummy), '--model-root', str(d),
                '--runtime-dir', str(d), '--profile', str(dummy), '--workload', str(dummy),
            ])
            self.assertEqual((opts.cut, opts.layers, opts.experts_per_layer), (20, 32, 256))
            self.assertEqual((opts.expert_slots, opts.fixed_gpu_experts), (5000, 4800))

    def test_tunnel_doctor_simulate_and_write_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_cfg = Path(tmp) / 'generated-tunnel.json'
            proc = subprocess.run([
                sys.executable, str(PROJECT / 'tunnel-doctor.py'),
                '--simulate', '--quant', 'iq4_xs',
                '--head-vram-gib', '23', '--head-ram-gib', '60',
                '--tail-vram-gib', '11.8', '--tail-ram-gib', '26',
                '--prefill-batch', '2048', '--drafting', 'dflash2',
                '--write-config', str(out_cfg), '--json',
            ], capture_output=True, text=True, check=True)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload['ok'])
            self.assertTrue(payload['recommendation']['feasible'])
            self.assertTrue(out_cfg.is_file())
            written = tc.read_json(out_cfg)
            self.assertEqual(written['schema_version'], 2)
            self.assertGreater(written['head_experts'], 2600)
            self.assertGreaterEqual(written['cut'], 24)
            # Re-resolving generated template must succeed
            resolved = tc.resolve_tunnel_config(written)
            self.assertEqual(resolved['cut'], written['cut'])

    def test_legacy_v1_config_backward_compatibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Qwen-Q4-v31'
            (root / 'pack').mkdir(parents=True)
            (root / 'gguf').mkdir(parents=True)
            shards = [
                {'name': f'Qwen3.8-Flash-Next-UD-Q4_K_XL-{i:05d}-of-00004.gguf', 'size': 1024, 'sha256': '0' * 64}
                for i in range(1, 5)
            ]
            tc.write_json(root / 'pack-receipt.json', {'revision': tc.LEGACY_REVISION, 'shards': shards})
            (root / 'pack/native_experts.txt').write_text(
                '# strata native experts v4 (n_expert 512)\n'
                + ''.join(f'{l} 12 7 0 3072000 0 0 0\n' for l in range(48)),
                encoding='utf-8',
            )
            legacy_v1 = {
                'connection': '.local/connection.json',
                'bridge_port': 55009,
                'prefill_batch': 2048,
                'drafting': 'dflash2',
                'head': {'model_root': str(root), 'runtime_dir': 'C:/CUDA/bin', 'ple_table': 'D:/engram-Q8_0.gguf'},
                'tail': {'model_root': 'C:/Models/Qwen', 'runtime_dir': 'C:/CUDA/bin', 'ple_table': 'C:/engram-Q8_0.gguf'},
            }
            resolved = tc.resolve_tunnel_config(legacy_v1)
            self.assertEqual(resolved['cut'], 31)
            self.assertEqual(resolved['_resolved_model']['id'], tc.LEGACY_MODEL_ID)
            self.assertEqual(resolved['_resolved_placement']['head'], (1500, 1280, 44))
            self.assertEqual(resolved['_resolved_placement']['tail'], (1700, 2112, 22))
            self.assertEqual(resolved['_resolved_model']['ple']['verify'], 'pinned')

    def test_dynamic_expert_and_dflash_window_config(self):
        cfg = {
            'connection': '.local/connection.json',
            'bridge_port': 55009,
            'cut': 34,
            'prefill_batch': 2048,
            'drafting': 'dflash2',
            'spec_width': 5,
            'spec_split': False,
            'pool_workers': 6,
            'adapt_every': 2,
            'adapt_swaps': 96,
            'head_pcie_frac': 0.35,
            'tail_pcie_frac': 0.25,
            'head_partial_pin_gib': 18,
            'tail_partial_pin_gib': 8,
            'deterministic': True,
            'l2_prefetch': True,
            'head_experts': 1216,
            'tail_experts': 2304,
            'head_ram_gib': 48,
            'tail_ram_gib': 17,
            'model': {'layers': 48, 'experts_per_layer': 512, 'ple': {'enabled': False}},
            'head': {'model_root': 'D:/nonexistent', 'runtime_dir': 'C:/CUDA/bin'},
            'tail': {'model_root': 'C:/nonexistent', 'runtime_dir': 'C:/CUDA/bin'},
        }
        resolved = tc.resolve_tunnel_config(cfg)
        self.assertEqual(resolved['spec_width'], 5)
        self.assertIs(resolved['spec_split'], False)
        self.assertEqual(resolved['head_pool_workers'], 6)
        self.assertEqual(resolved['tail_pool_workers'], 6)
        self.assertEqual(resolved['head_adapt_every'], 2)
        self.assertEqual(resolved['head_adapt_swaps'], 96)
        self.assertAlmostEqual(resolved['head_pcie_frac'], 0.35)
        self.assertAlmostEqual(resolved['tail_pcie_frac'], 0.25)
        self.assertAlmostEqual(resolved['head_partial_pin_gib'], 18.0)
        self.assertAlmostEqual(resolved['tail_partial_pin_gib'], 8.0)
        self.assertTrue(resolved['deterministic'])
        self.assertTrue(resolved['l2_prefetch'])

        stage = runpy.run_path(str(PROJECT / 'run-qwen-tcp-stage.py'))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / 'pack').mkdir()
            (p / 'gguf').mkdir()
            for fn in ('pack/dense.bin', 'pack/index.txt', 'gguf/s1.gguf', 'gguf/s4.gguf', 'prof.bin', 'exe.bin', 'work.json'):
                (p / fn).write_bytes(b'ok')
            dual = runpy.run_path(str(PROJECT / 'run-qwen-dual.py'))
            resolved['head']['model_root'] = str(p)
            resolved['model']['shards'] = ['s1.gguf', 's4.gguf']
            resolved['_resolved_model']['shards'] = ['s1.gguf', 's4.gguf']
            work = dual['make_workload'](resolved, [1, 2, 3], 16, [248046])
            self.assertEqual(work['version'], '0.1.75')
            self.assertEqual(work['environment']['STRATA_DETERMINISTIC'], '1')
            self.assertEqual(work['environment']['STRATA_L2_PF'], '1')
            self.assertEqual(work['environment']['STRATA_ROUTE_PRIOR'], '0')
            self.assertEqual(work['environment']['STRATA_ROUTE_TAIL_SKIP'], '0')
            tc.write_json(p / 'work.json', work)
            opts = stage['parse_options']([
                'head', '--run-id', 'a' * 32, '--port', '55009', '--cut', '34', '--resident',
                '--spec-width', '5', '--no-spec-split', '--draft-taps', '5,15,25,35,45',
                '--draft-model', str(p / 'exe.bin'), '--draft-vocab', str(p / 'exe.bin'),
                '--pool-workers', '6', '--adapt-every', '2', '--adapt-swaps', '96',
                '--pcie-frac', '0.35', '--partial-pin-gib', '18',
                '--expert-slots', '1216', '--fixed-gpu-experts', '1216', '--resident-gib', '48',
                '--engine', str(p / 'exe.bin'), '--bridge', str(p / 'exe.bin'), '--model-root', str(p),
                '--runtime-dir', str(p), '--profile', str(p / 'prof.bin'), '--workload', str(p / 'work.json'),
            ])
            wargs = stage['worker_args'](opts, work)
            self.assertEqual(wargs[wargs.index('--spec') + 1], '5')
            self.assertIn('--no-spec-split', wargs)
            self.assertNotIn('--spec-split', wargs)
            self.assertEqual(wargs[wargs.index('--pool-workers') + 1], '6')
            self.assertEqual(wargs[wargs.index('--adapt-every') + 1], '2')
            self.assertEqual(wargs[wargs.index('--adapt-swaps') + 1], '96')
            self.assertEqual(wargs[wargs.index('--pcie-frac') + 1], '0.35')

    def test_v1_no_embedded_cockpit_and_ecosystem_manifest(self):
        self.assertFalse((PROJECT / 'cockpit').exists(), 'Embedded cockpit/ directory must stay decoupled in v1.0+')
        manifest = json.loads((PROJECT / 'ecosystem.json').read_text(encoding='utf-8'))
        self.assertIn('cockpit', manifest['companions'])
        self.assertIn('earthdive', manifest['companions'])
        proc = subprocess.run(
            [sys.executable, str(PROJECT / 'fetch-companion.py'), '--list', '--json'],
            capture_output=True, text=True, check=True,
        )
        listed = json.loads(proc.stdout)
        self.assertEqual(listed['companions']['earthdive']['repo_url'], 'https://github.com/dongzn2017/EarthDive.git')

    def test_preflight_check_simulate_detects_gotchas_and_strategies(self):
        proc = subprocess.run(
            [sys.executable, str(PROJECT / 'checks' / 'preflight-check.py'), '--simulate', '--json'],
            capture_output=True, text=True, check=True,
        )
        report = json.loads(proc.stdout)
        codes = {f['code'] for f in report['findings']}
        self.assertIn('head.gcc15', codes)
        self.assertIn('head.oomd', codes)
        self.assertIn('tail.nvcc', codes)
        self.assertGreaterEqual(len(report['strategies']), 3)
        self.assertEqual(report['summary']['FAIL'], 0)

    def test_sanitization_no_private_leaks(self):
        import re
        patterns = [
            re.compile(r'D:\\WorkSpace\\LocalLlama', re.I),
            re.compile(r'\bvic5070\b', re.I),
            re.compile(r'\bVicBox\b', re.I),
            re.compile(r'192\.168\.0\.(157|80|184)\b'),
            re.compile(r'\b255Running\b', re.I),
            re.compile(r'/home/vic\b'),
            re.compile(r'DESKTOP-[A-Z0-9]+'),
        ]
        hits = []
        for path in PROJECT.rglob('*'):
            if not path.is_file() or '.git' in path.parts or '__pycache__' in path.parts or path.name == 'test_tunnel_decoupling.py':
                continue
            if path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.bin', '.gguf'):
                continue
            txt = path.read_text(encoding='utf-8', errors='ignore')
            for pat in patterns:
                if pat.search(txt):
                    hits.append(f'{path.relative_to(PROJECT)} matched {pat.pattern}')
        self.assertEqual(hits, [], msg='Private leaks found:\n' + '\n'.join(hits))


if __name__ == '__main__':
    unittest.main(verbosity=2)
