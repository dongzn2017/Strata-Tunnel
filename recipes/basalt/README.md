# Basalt v0.12.0 (one PC, Blackwell primary GPU)

| Catalog id | Model pack | RAM |
| --- | --- | --- |
| `basalt-qwen4` | Qwen4-35B-A3B NVFP4 | 32 GB+ |
| `basalt-mistral5` | Mistral 5 Nano MXFP4 | 64 GB+ |
| `basalt-hy41-stq` | Hy4.1-Flash STQ 3.0 bpw (community, experimental) | 64–96 GB |
| `basalt-hy41` | Hy4.1-Flash NVFP4 | 96 GB+ |

Pinned to [jesdga95/basalt](https://github.com/jesdga95/basalt) `v0.12.0` (commit `09a63c2`) and the
pack revisions in [catalog.json](../../catalog/catalog.json).

**Needs:** primary GPU of compute capability 12.0 or 12.1, driver 580.95.05+, glibc 2.38+ (Ubuntu
24.04 yes, 22.04 no), [uv](https://docs.astral.sh/uv/), and cuBLAS 13 on the loader path (`ldconfig`,
or `LD_LIBRARY_PATH` in the step env).

Status: the maintainer runs `v0.12.0` on a 12 GB Blackwell + 64 GB RAM host with Qwen4, Mistral 5
Nano, and Hy4.1 STQ. The defaults below stay conservative (128K context, vision off, higher VRAM
reserve); verified tuning references are listed in the playbook. Thinking stays **uncapped (free
thinking)** — Basalt never injects `--reasoning-budget-tokens`.

## Run

After `plan.py --write-profile profile.toml` (see [AGENT_DEPLOY.md](../../AGENT_DEPLOY.md)):

```bash
python3 agent/stage.py basalt-qwen4                      # engine and pack, verified
eval "$(python3 agent/profiles.py env profile.toml --step 0)"
recipes/basalt/scripts/setup_basalt.sh                   # uv sync, basalt doctor
python3 agent/profiles.py exec profile.toml --step 0     # stays in the foreground
```

Without a profile, copy [config.example.env](config.example.env) to `config.env` and run
`scripts/run_basalt.sh`.

**LAN access:** set `BIND_HOST` and `API_KEY_FILE` (a private file with one key of 16+ characters)
in the step env, or use `plan.py --lan`. An address beyond loopback without a key is refused.

## Tuning playbook

Change one knob at a time, in `profile.toml` only.

| Knob | Start | Direction and cost | Turned too far when |
| --- | --- | --- | --- |
| endpoint `context` | 128K (12 GB), 256K (24 GB) | longer history; the KV cache takes VRAM from experts | out of memory at load, or decode slows down |
| `BASALT_KV` | `nvfp4` (Qwen4), unset (others) | more bits keep precision and use more VRAM (`int8`, `fp16`) | fewer experts on the card, lower tok/s |
| `BASALT_VRAM_RESERVE_MIB` | 544 (Qwen4), 512 | lower puts more experts on the card | out of memory on long prompts: raise it again |
| `BASALT_PLE_IO` | `direct` | `ram` keeps the Qwen4 n-gram table (about 11 GiB) in RAM instead of reading it from SSD | `free -h` near zero, swapping |
| `BASALT_KV_RESIDENT` | unset | keep only part of the KV in VRAM | slower long-context prefill |
| `BASALT_DRAFTER`, `BASALT_SPEC` | unset | choose the drafter and its window; `BASALT_SPEC=0` turns drafting off | decode is not faster than with drafting off |
| `BASALT_MEDIA_CACHE` | `off` | `on` enables `--media-cache` (reuses encoded image embeddings with `--vision dynamic`) | high RAM use with many images |
| `BASALT_POOL_WORKERS` | unset | CPU expert threads; automatic by default | lower tok/s than unset |

### Verified 12 GB Blackwell + 64 GB RAM reference runs (`v0.12.0`)

Keep the conservative defaults for first boot, then step up one knob at a time:

| Model | Context | Key overrides |
| --- | --- | --- |
| Qwen4-35B-A3B NVFP4 | 256K | `BASALT_SPEC=12` (DFlash2), `BASALT_VRAM_RESERVE_MIB=160`, `vision = true` (`--vision dynamic`) |
| Mistral 5 Nano MXFP4 | 256K | `BASALT_KV=int8`, `vision = true`, `BASALT_MEDIA_CACHE=on` |
| Hy4.1-Flash STQ 3.0 bpw | 128K | `BASALT_KV=fp8`, DFly2.1 drafter, `vision = true` (0 SSD expert spillover) |

Watch: the startup log (expert placement), `nvidia-smi`, `free -h`, and
`curl -s 'http://127.0.0.1:8080/metrics?format=prometheus'` (`basalt_ram_experts_bytes`,
`basalt_kv_cache_used_tokens_peak`, `basalt_gpu_memory_used_bytes_peak`).
