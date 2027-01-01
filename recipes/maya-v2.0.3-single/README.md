# MayaEngine v2.0.3 (one PC)

| Catalog id | Model | RAM |
| --- | --- | --- |
| `maya2-nemochonk-s` | Mistral 5 Nano Maya-S | 48 GB+ |
| `maya2-hy4-xs` | Hy4.1-Flash Maya-XS (108 GB on disk) | 64 GB+ |

Pinned to [mw00/MayaEngine](https://github.com/mw00/MayaEngine) `v2.0.3` (commit `326a3ea`). The
installer, its Ed25519 signature and the weights are verified by SHA-256.

**Needs:** Linux x86-64 with **glibc 2.38 or newer** (Ubuntu 24.04 or Debian 13; the binaries do not
run on Ubuntu 22.04), Python 3.10+, NVIDIA GPU of compute capability 7.0 or newer.

Two-PC setups do not use this version: see the [v1.2.48 recipe](../maya-v1.2.48-ds4/README.md).

Status: the flags below are checked against the v2.0.3 source. `TODO(verify-on-host)`: the headless
install and the first launch of each model.

## Limits

- **Output length:** the server default is `max_tokens` 256 and there is no server option. Every
  client must send `max_tokens` of **16384 or more**, or answers are cut off at 256 tokens.
- `/v1/models` does not report context or modalities, so `profiles.py verify` shows `Unverified`.
- Pictures are not enabled by this recipe.
- Mistral 5 Nano takes only `f16` or `f32` for the KV cache.

## Run

```bash
python3 agent/stage.py maya2-nemochonk-s
eval "$(python3 agent/profiles.py env profile.toml --step 0)"
recipes/maya-v2.0.3-single/scripts/install_maya.sh
python3 agent/profiles.py exec profile.toml --step 0     # stays in the foreground
```

**LAN access:** set `BIND_HOST` and `API_KEY_FILE` in the step env (or use `plan.py --lan`). The
server accepts a key only on its command line or from a saved config, so the launcher writes a
private config (mode 0600) under `MAYA_DATA_DIR/strata-tunnel/` and passes that. With a wildcard
address, requests from web pages in a browser are refused; other clients work.

## Tuning playbook

| Knob | Start | Direction and cost | Turned too far when |
| --- | --- | --- | --- |
| endpoint `context` | 64K (12 GB), 128K (24 GB) | longer history; more KV | load fails or decode slows down |
| `MAYA_DRAFTING` | `off` | `auto` drafts when the model has a drafter, `lookup` reuses the prompt; uses memory | decode not faster |
| `MAYA_KV` | unset | KV cache format (`f16`/`f32` for Mistral 5 Nano) | out of memory, or worse answers |
| `MAYA_VRAM_RESERVE_MIB` | unset | VRAM kept free; lower puts more experts on the card | out of memory on long prompts |
| `MAYA_CPU_THREADS` | unset | CPU expert threads; automatic by default | lower tok/s than unset |
| `MAYA_GPUS` | `0` | which GPU to use | — |

Watch: the startup log, `nvidia-smi`, `free -h`, and tokens per second in the responses.
