# MayaEngine v2.0.0 (one PC)

| Catalog id | Model | RAM |
| --- | --- | --- |
| `maya2-nemochonk-s` | Mistral 5 Nano Maya-S | 48 GB+ |
| `maya2-hy4-xs` | Hy4.1-Flash Maya-XS (108 GB on disk) | 64 GB+ |

Pinned to [mw00/MayaEngine](https://github.com/mw00/MayaEngine) `v2.0.0`: the Linux installer and
the weights are verified by SHA-256. Upstream has since published v2.0.1 and v2.0.2 with fixes for
the Linux installer signature and Ubuntu 22.04/24.04 compatibility. If the install fails on those
grounds, report it; do not switch versions without deciding to.

Two-PC setups do not use this version: see the [v1.2.48 recipe](../maya-v1.2.48-ds4/README.md).

Status: **not run.** `TODO(verify-on-host)`: the headless install, whether `maya setup` is needed
before `serve`, the launcher location `~/.local/bin/maya`, and the values below.

## Limits

- **Output length:** the server default is `max_tokens` 256 and there is no server option. Clients
  must send `max_tokens` (16384 or more).
- `/v1/models` does not report context or modalities, so `profiles.py verify` shows `Unverified`.
- The API key can only be given on the command line, where `ps` shows it. The launcher therefore
  stays on loopback; use an SSH tunnel from other PCs.
- Pictures are refused by the launcher until tested.

## Run

```bash
python3 agent/stage.py maya2-nemochonk-s
eval "$(python3 agent/profiles.py env profile.toml --step 0)"
recipes/maya-v2.0.0-single/scripts/install_maya.sh
python3 agent/profiles.py exec profile.toml --step 0     # stays in the foreground
```

## Tuning playbook

| Knob | Start | Direction and cost | Turned too far when |
| --- | --- | --- | --- |
| endpoint `context` | 64K (12 GB), 128K (24 GB) | longer history; more KV | load fails or decode slows down |
| `MAYA_KV` | `q8` | KV cache format; a smaller one saves memory | out of memory, or worse answers |
| `MAYA_DRAFTING` | `off` | `auto` drafts when the model has a drafter; uses memory | decode not faster |
| `MAYA_GPUS` | `0` | which GPU to use | — |

Watch: the startup log, `nvidia-smi`, `free -h`, and tokens per second in the responses.
