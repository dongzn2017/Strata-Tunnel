# MayaEngine v2 single-host (pinned to v2.0.3)

| Catalog id | Model | RAM |
| --- | --- | --- |
| `maya2-mistral5-s` | Mistral 5 Nano Maya-S | 48 GB+ |
| `maya2-hy4-xs` | Hy4.1-Flash Maya-XS (108 GB on disk) | 64 GB+ |

Pinned to [mw00/MayaEngine](https://github.com/mw00/MayaEngine) **`v2.0.3`** (commit `326a3ea`;
skips `v2.0.0`–`v2.0.2`). The recipe directory stays version-agnostic (`recipes/maya-v2-single/`)
while [catalog.json](../../catalog/catalog.json) pins the exact release, installer SHA-256, Ed25519
signature, and weights.

What `v2.0.3` brings over `v2.0.0`/`v2.0.1`:
- Includes `v2.0.2`'s **Ubuntu 24.04 LTS / Debian 13** compatibility (`GLIBC <= 2.38` shim) and
  hardware-matched Linux GPU pack selection (prevents pulling `hip-rocm7` on NVIDIA/CPU hosts);
- Adds `v2.0.3`'s **slot isolation & clearer 503 diagnostics** (`engine_refusal`, `slot_busy_timeout`,
  etc.) and **single-host multi-GPU DS4 per-rank expert deduplication** (`expert_id % tp_degree == tp_rank`).

**Needs:** Linux x86-64 with **glibc 2.38 or newer** (Ubuntu 24.04 or Debian 13; the binaries do not
run on Ubuntu 22.04), Python 3.10+, NVIDIA GPU of compute capability 7.0 or newer.

**Single-host only:** upstream `v2.0.3` multi-GPU is single-host tensor-parallel (`--gpus 0,1`),
with **no cross-host TCP layer split**. Two-PC setups use the locked
[v1.2.48 DS4 recipe](../maya-v1.2.48-ds4/README.md) instead.

Status: all CLI flags and `server_settings.json` keys below are verified against the `v2.0.3`
upstream source (`maya_app/cli.py`, `maya_app/serve/http_server.py`, `maya_app/serve/engine_process.py`).
`TODO(verify-on-host)`: headless install and first runtime launch of each model.

## Limits

- **CRITICAL — Output length (`max_tokens`):** the server default is `max_tokens = 256` and there is
  no server CLI flag to raise it. **Every client MUST explicitly send `max_tokens >= 16384`**,
  otherwise responses will be truncated at 256 tokens.
- **Upstream `v2.0.3` known limits:** `Mistral 5 Nano` Q8 KV cache (currently `f16`/`f32` only) and
  `Hy4.1-Flash` decode speed catch-up are still planned for `v2.0.4`. On a single Blackwell GPU,
  prefer [Basalt v0.12.0](../basalt/README.md) first.
- `/v1/models` does not report context or modalities, so `profiles.py verify` shows `Unverified`.
- Pictures are not enabled by this recipe.

## Run

```bash
python3 agent/stage.py maya2-mistral5-s
eval "$(python3 agent/profiles.py env profile.toml --step 0)"
recipes/maya-v2-single/scripts/install_maya.sh
python3 agent/profiles.py exec profile.toml --step 0     # stays in the foreground
```

Without a profile, copy [config.example.env](config.example.env) to `config.env` and run
`scripts/run_maya_serve.sh`.

**LAN access:** set `BIND_HOST` and `API_KEY_FILE` in the step env (or use `plan.py --lan`). The
server accepts a key only on its command line or from a saved config, so the launcher writes a
private config (mode 0600) under `MAYA_DATA_DIR/strata-tunnel/` and passes that. With a wildcard
address, requests from web pages in a browser are refused; other clients work.

## Native thinking truncation & tuning playbook

Checked against `v2.0.3` source:
- **`thinking_budget`**: `maya serve` has no CLI flag for this; `run_maya_serve.sh` writes
  `"thinking_budget"` into `${MAYA_CONFIG_DIR:-$MAYA_DATA_DIR/config}/server_settings.json`
  (default `4096`; `0` or empty writes `0`, which disables server-side truncation because
  `engine_process.py` only forwards `think_budget` when `> 0`). Clients may also pass
  `thinking_budget` / `reasoning_budget` per request.
- **`reasoning_effort`**: `v2.0.3` has **no server-level CLI flag or `server_settings.json` default**
  for `reasoning_effort`; pass it **per request** in the HTTP JSON body (`"low"` / `"high"` / `"max"`
  on Mistral 5 Nano (upstream model id `nemochonk`); `"no_think"` / `"high"` on Hy4.1-Flash (`hy4`)).

| Knob | Start | Direction and cost | Turned too far when |
| --- | --- | --- | --- |
| endpoint `context` | 64K (12 GB), 128K (24 GB) | longer history; more KV | load fails or decode slows down |
| `thinking_budget` (`THINKING_BUDGET`) | 4096 (`0` = uncapped) | native hard thinking cap persisted in `server_settings.json` | reasoning stops too early, or long silent wait |
| `MAYA_DRAFTING` | `off` | `auto` drafts when the model has a drafter, `lookup` reuses the prompt; uses memory | decode not faster |
| `MAYA_KV` | unset | KV cache format (`f16`/`f32` for Mistral 5 Nano in `v2.0.3`) | out of memory, or worse answers |
| `MAYA_VRAM_RESERVE_MIB` | unset | VRAM kept free; lower puts more experts on the card | out of memory on long prompts |
| `MAYA_CPU_THREADS` | unset | CPU expert threads; automatic by default | lower tok/s than unset |
| `MAYA_GPUS` | `0` | which GPU(s) on this host to use (single-host TP only) | — |

Watch: the startup log, `nvidia-smi`, `free -h`, and tokens per second in the responses.
