# Basalt v0.12.0 (one PC, Blackwell primary GPU)

Models: Qwen4-35B-A3B (`basalt-qwen4`), Mistral 5 Nano (`basalt-mistral5`), Hy4.1-Flash
(`basalt-hy41`). Pinned to [jesdga95/basalt](https://github.com/jesdga95/basalt) `v0.12.0`
(commit `09a63c2`) and the pack revisions in [catalog.json](../../catalog/catalog.json).

**Needs:** primary GPU of compute capability 12.0 or 12.1, driver 580.95.05+, glibc 2.38+ (Ubuntu
24.04 yes, 22.04 no), cuBLAS 13 on the loader path, [uv](https://docs.astral.sh/uv/).

Status: an earlier release of this project ran the Qwen4 pack at 256K with `--kv nvfp4` on a 12 GB
Blackwell card, but with Basalt v0.10.0, `--ple-io ram` and a 300 MiB reserve. v0.12.0 and these
scripts have not been run on real hardware. `TODO(verify-on-host)`: a first launch of each of the
three packs, and whether cuBLAS needs `LD_LIBRARY_PATH` in the step env.

## Run

After `plan.py --write-profile profile.toml` (see [AGENT_DEPLOY.md](../../AGENT_DEPLOY.md)):

```bash
python3 agent/stage.py basalt-qwen4                      # engine and pack, verified
eval "$(python3 agent/profiles.py env profile.toml --step 0)"
recipes/basalt/scripts/setup_basalt.sh                   # uv sync, basalt doctor
python3 agent/profiles.py exec profile.toml --step 0     # stays in the foreground
```

LAN access: set `ST_HOST` in the step env and `ST_API_KEY_FILE` to a private file with one key of
16+ characters. A wildcard or LAN address without it is refused.

## Tuning playbook

Change one knob at a time, in `profile.toml` only.

| Knob | Start | Direction and cost | Turned too far when |
| --- | --- | --- | --- |
| endpoint `context` | 128K (12 GB), 256K (24 GB) | longer history; the KV cache takes VRAM from experts | out of memory at load, or decode slows down |
| `BASALT_KV` | `nvfp4` (Qwen4) | `int8` or `fp16` keep more precision and use more VRAM | fewer experts on the card, lower tok/s |
| `BASALT_VRAM_RESERVE_MIB` | 544 (Qwen4), 512 | lower puts more experts on the card | out of memory on long prompts: raise it again |
| `BASALT_PLE_IO` | `direct` | `ram` keeps the Qwen4 n-gram table (about 11 GiB) in RAM instead of reading it from SSD | `free -h` near zero, swapping |
| `BASALT_KV_RESIDENT` | unset | keep only part of the KV in VRAM | slower long-context prefill |
| `BASALT_DRAFTER`, `BASALT_SPEC` | unset | choose the drafter and its window; `BASALT_SPEC=0` turns drafting off | decode is not faster than with drafting off |
| `BASALT_POOL_WORKERS` | unset | CPU expert threads; automatic by default | lower tok/s than unset |

Watch: the startup log (expert placement), `nvidia-smi`, `free -h`, and
`curl -s 'http://127.0.0.1:8080/metrics?format=prometheus'` (`basalt_ram_experts_bytes`,
`basalt_kv_cache_used_tokens_peak`, `basalt_gpu_memory_used_bytes_peak`).
