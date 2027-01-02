# MayaEngine v2 single-host (pinned to v2.0.4)

| Catalog id | Model | RAM |
| --- | --- | --- |
| `maya2-mistral5-s` | Mistral 5 Nano Maya-S | 48 GB+ |
| `maya2-hy4-xs` | Hy4.1-Flash Maya-XS (108 GB on disk) | 64 GB+ |

Pinned to [mw00/MayaEngine](https://github.com/mw00/MayaEngine) **`v2.0.4`** (commit `85bd8da`).
The recipe directory stays version-agnostic (`recipes/maya-v2-single/`) while
[catalog.json](../../catalog/catalog.json) pins the exact tag, commit, and weight SHA-256 checksums.

What `v2.0.4` brings over `v2.0.3`:
- **Mistral 5 Nano native `Q8` KV cache restored** (`#2476`, `#2516`) plus AVX-512 CPU RAM expert GEMM kernels;
- **Hy4.1-Flash & Qwen4-35B-A3B speedups** (`sm_75+` tensor-core MLA attention, dynamic `MTP + Lookup`);
- **Restored `v1.2.48` per-model defaults & host calibration**, plus strictly opt-in API keys;
- Retains `v2.0.2`/`v2.0.3`'s slot isolation, 503 diagnostics, and single-host multi-GPU DS4 expert deduplication.

**Source release note:** upstream ships **`v2.0.4` as source-only** (build `maya-core` from source
with CMake + CUDA via `scripts/install_maya.sh`); pre-compiled Linux `.sh` installers remain on
`v2.0.3` on GitHub Releases. If your host has no CUDA compiler, prefer
[Basalt v0.12.0](../basalt/README.md) (Blackwell) or [Strata / PolyStrata](../strata/README.md).

**Needs:** Linux x86-64, NVIDIA GPU of compute capability 7.0 or newer, Python 3.10+ (zero third-party
pip packages required for text serving), plus `git`, `cmake` 3.24+, C++20 `g++`, and `nvcc`.

**Single-host only:** upstream `v2.0.4` multi-GPU is single-host tensor-parallel (`--gpus 0,1`),
with **no cross-host TCP layer split**. Two-PC setups use the locked
[v1.2.48 DS4 recipe](../maya-v1.2.48-ds4/README.md) instead.

Status: all CMake flags, CLI flags, `guard_isolated_dev_root` handling (`env -u MAYA_DATA_DIR` with
`--allow-dev-binary --core-bin`), and `server_settings.json` keys are verified against the `v2.0.4`
upstream source. `TODO(verify-on-host)`: first source build and runtime launch of `v2.0.4`.

## Limits

- **CRITICAL — Output length (`max_tokens`):** the server default is `max_tokens = 256` and there is
  no server CLI flag to raise it. **Every client MUST explicitly send `max_tokens >= 16384`**,
  otherwise responses will be truncated at 256 tokens.
- `/v1/models` does not report context or modalities, so `profiles.py verify` shows `Unverified`.
- Pictures are not enabled by this recipe.
- Single-card Blackwell still prefers [Basalt v0.12.0](../basalt/README.md) for prebuilt zero-compile setup.

## Run

```bash
python3 agent/stage.py maya2-mistral5-s                  # weights only, SHA-256 verified
eval "$(python3 agent/profiles.py env profile.toml --step 0)"
recipes/maya-v2-single/scripts/install_maya.sh           # clones v2.0.4 & builds maya-core (CUDA monolith)
python3 agent/profiles.py exec profile.toml --step 0     # stays in the foreground
```

Without a profile, copy [config.example.env](config.example.env) to `config.env`, run
`scripts/install_maya.sh` once, then run `scripts/run_maya_serve.sh`.

**LAN access:** set `BIND_HOST` and `API_KEY_FILE` in the step env (or use `plan.py --lan`). The
server accepts a key only on its command line or from a saved config, so the launcher writes a
private config (mode 0600) under `MAYA_DATA_DIR/strata-tunnel/` and passes that.

## Native thinking truncation & tuning playbook

Checked against `v2.0.4` source:
- **`thinking_budget`**: `maya serve` has no CLI flag for this; `run_maya_serve.sh` writes
  `"thinking_budget"` into `${MAYA_CONFIG_DIR:-$MAYA_DATA_DIR/config}/server_settings.json`
  (default `4096`; `0` or empty writes `0`, disabling server-side truncation). Clients may also pass
  `thinking_budget` / `reasoning_budget` per request.
- **`reasoning_effort`**: `v2.0.4` has **no server-level CLI flag or `server_settings.json` default**
  for `reasoning_effort`; pass it **per request** in the HTTP JSON body (`"low"` / `"high"` / `"max"`
  on Mistral 5 Nano (upstream model id `nemochonk`); `"no_think"` / `"high"` on Hy4.1-Flash (`hy4`)).

| Knob | Start | Direction and cost | Turned too far when |
| --- | --- | --- | --- |
| endpoint `context` | 64K (12 GB), 128K (24 GB) | longer history; more KV | load fails or decode slows down |
| `thinking_budget` (`THINKING_BUDGET`) | 4096 (`0` = uncapped) | native hard thinking cap persisted in `server_settings.json` | reasoning stops too early, or long silent wait |
| `MAYA_DRAFTING` | `off` | `auto` drafts when the model has a drafter, `lookup` reuses the prompt; uses memory | decode not faster |
| `MAYA_KV` | unset (engine default) | KV cache format (`q8` restored for Mistral 5 Nano in `v2.0.4`) | out of memory, or worse answers |
| `MAYA_VRAM_RESERVE_MIB` | unset | VRAM kept free; lower puts more experts on the card | out of memory on long prompts |
| `MAYA_CPU_THREADS` | unset | CPU expert threads; automatic by default | lower tok/s than unset |
| `MAYA_GPUS` | `0` | which GPU(s) on this host to use (single-host TP only) | — |

Watch: the startup log, `nvidia-smi`, `free -h`, and tokens per second in the responses.
