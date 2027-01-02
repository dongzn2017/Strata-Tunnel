# Maya v1.2.48 dual-GPU DS4-1214 (Maya-XS)

One model, DeepSeek-V4.1-Flash-1214, split layer-wise across two PCs over Maya's native TCP link:
128K context, 16K output, 4K native thinking budget and DSpark drafting. **Text only**, see below.
Catalog id `maya-ds4-dual`.

Upstream MayaEngine `v2.0.4` multi-GPU is single-host tensor-parallel only (no cross-host TCP layer
split), so dual-PC Maya stays locked to `v1.2.48` (`580ba5b`) and recommends **only**
`DeepSeek-V4.1-Flash-1214 (Maya-XS)`.

Step-by-step commands with success criteria are in [AGENT_DEPLOY.md](../../AGENT_DEPLOY.md).

## Pictures do not work in the split

In `v1.2.48` the cross-PC link does not carry pictures: with `MAYA_MIXED_FRONT` (set by these
scripts) a request with an image is answered with `pictures are not read with two GPUs`. The
weights and the index still include the vision tower. Keep `vision = false` in `profile.toml`: the
front launcher refuses `vision = true`. `scripts/check_ready.py --vision` tests pictures if a later
engine version adds support.

## Hardware this was run on

| | Front node | Back node |
| --- | --- | --- |
| GPU | 12 GB, compute capability 12.0 (`CUDA_ARCH=120`) | 12 GB, compute capability 8.6 (`CUDA_ARCH=86`) |
| RAM | 64 GB | 32 GB |
| Disk | about 285 GB free NVMe | about 285 GB free NVMe |
| Holds | layers `0:24`, HTTP API | layers `25:39`, output head, all DSpark experts |

Linux x86-64, CUDA 12.x or newer (Blackwell needs 12.8+), CMake 3.24+, g++, Python 3.10+ with `venv`.
A direct wired link between the nodes is strongly preferred.

The operator reported about 16–24 tok/s decode on this hardware with the original launch scripts.
The scripts here are a cleaned-up version of those and still need a fresh run on real machines.

## Files

| File | Purpose |
| --- | --- |
| `config.example.env` | Copy to `config.env` on each node (manual launches without a profile) |
| `requirements.txt` | Python packages for `.venv`, including `jsonschema` for structured output |
| `weights.sha256` | SHA-256 of all nine weight files at the pinned Hugging Face revision |
| `scripts/preflight.sh` | Read-only hardware and toolchain check |
| `scripts/build_maya_ds4.sh` | Clone v1.2.48, build `maya-ds4` for `CUDA_ARCH`, create the venv |
| `scripts/download_weights.sh` | Resumable, verified download |
| `scripts/pack_model.sh` | Build the zero-copy `maya-ds4/` index |
| `scripts/sync_to_back.sh` | Copy weights and index to the back node |
| `scripts/run_ds4_back.sh`, `scripts/run_ds4_front_serve.sh` | Foreground `exec` launchers |
| `scripts/check_ready.py` | Expected model listed, then a text request with a checked answer |
| `ds4_front.example.json` | Template the front launcher renders to `$MAYA_ROOT/ds4_front.json` |
| `dual_ds4.profile.example.toml` | `profile.toml` example ([contract](../../PROFILE_SPEC.md)) |

## Tuning playbook

Change one knob at a time, in `profile.toml` only (`context`, `output`, `thinking_budget`, and
optional `reasoning_effort` on the endpoint; the rest in the step `env` tables). The start values
are conservative for 12 GB cards.

| Knob | Start (front / back) | Direction and cost | Turned too far when |
| --- | --- | --- | --- |
| `context` | 131072 (floor 65536) | longer history; more KV, fewer experts in VRAM | out of memory at load, slower decode |
| `thinking_budget` (`THINKING_BUDGET`) | 4096 (`0` = uncapped) | hard token cap for native thinking truncation; smooth close at next sentence end | answers cut off by `output`, or reasoning stops too early |
| `reasoning_effort` (`REASONING_EFFORT`) | unset | soft prompt hint (`none`/`low`/`medium`/`high` or `1..100`, integer written as JSON number) | `> 100` is rejected; use `thinking_budget` for token caps |
| `MAYA_SSD_CACHE` | 44 / 22 GB | more experts in RAM, fewer SSD reads | `free -h` near zero, swap (`vmstat 1` si/so), process killed |
| `MAYA_SPLIT` (both steps) | 25 | higher puts more layers on the front card | that card runs out of VRAM at load |
| `MAYA_DS4_RESIDENT_SKIP_W`, `MAYA_DS4_DISK_SKIP_W` | 0.04 / 0.08 | higher skips more low-weight experts: faster, less exact; 0 is off | worse answers on the same prompts |
| `MAYA_DS4_SKIP_KEEP_MIN` | 4 | experts always kept when skipping; lower is faster | worse answers |
| `MAYA_DSPARK` (both steps) | `on` | drafting; `off` saves memory | decode is not faster with it on |

### Native thinking truncation (DS4)

On DeepSeek-V4.1-Flash, `reasoning_effort` is **only a prompt-level soft hint** (for example,
`"low"` maps to ~50 of 100 in `ds41_encoding.py` and will **not** hard-brake runaway thinking).
Real hard truncation comes from `thinking_budget`: once reasoning reaches the budget, the engine
smoothly closes the thinking block at the next sentence boundary and transitions into the answer
(compatible with DSpark). Setting `THINKING_BUDGET=0` (or empty) writes `"thinking_budget": 0` to
`ds4_front.json`, disabling server-side truncation.

Per-request override reference tiers (pass in the `/v1/chat/completions` JSON body, no external MCP
or SSE proxy needed):

| Scenario | Per-request `reasoning_effort` | Per-request `thinking_budget` | Behavior |
| --- | --- | --- | --- |
| Quick code edits / summarization | `"none"` | (omitted) | 0 thinking, direct output |
| Daily Build coding | `15`–`20` | `1500`–`2048` | Concise reasoning, hard-capped before runaway loops |
| Plan / complex debugging | `"high"` | `8192` (or `0` uncapped) | Deep reasoning with generous or uncapped budget |

Watch: `logs/front-*.log` and `back-*.log`, `nvidia-smi`, `free -h`, `vmstat 1`, and tokens per
second in the responses.

## Network and security

The default HTTP address is `127.0.0.1`. Reach it from another PC through an SSH tunnel:

```bash
ssh -N -L 127.0.0.1:18080:127.0.0.1:8080 <front-node-ssh-alias>
```

To listen on the LAN with a profile, set `BIND_HOST` and `API_KEY_FILE` in the front step env (or
let `plan.py --lan` write them; see [PROFILE_SPEC.md](../../PROFILE_SPEC.md)). Without a profile,
set `MAYA_HTTP_HOST` and `MAYA_API_KEY`. The front launcher refuses a non-loopback address without
a key of 16+ characters (for example `openssl rand -hex 24`). The key is read from the environment
so it does not show up in the process list. The link is plain HTTP: use it on a trusted network only.

Port 19090 on the back node has **no authentication and no encryption**. `MAYA_POOL_PEER` only
filters by source address. Firewall both ports:

```bash
# Front node: only the controlling PC may reach the API.
sudo ufw allow from <controller-ip> to any port 8080 proto tcp
sudo ufw deny 8080/tcp
# Back node: only the front node may reach the part server.
sudo ufw allow from <front-node-ip> to any port 19090 proto tcp
sudo ufw deny 19090/tcp
```

Add your SSH allow rule before enabling `ufw`, or you lock yourself out.

## Pitfalls

| Symptom | Cause and fix |
| --- | --- |
| Engine or tmux session disappears during the preload | `systemd-oomd` reacts to the page-cache pressure of a large `--ssd-cache`. `check_oomd.sh` refuses to start while it runs. |
| RAM use far above the cache size | `--mmap-experts auto` with `--ssd-cache` keeps two copies. Keep `--mmap-experts on`. |
| Experts slow down after a while with `--ssd-cache off` | They sit in evictable page cache instead of the engine's own memory. Set a cache size. |
| A request with an image is rejected | Expected: the split does not carry pictures (above). |
| `nvcc` rejects the compiler | Set `HOST_COMPILER=g++-14` (or an older release) and rebuild. |
| Port 8080 opens but requests fail | An open port is not readiness. Use `check_ready.py`. |
| Front cannot connect | Start the back node first and wait for `:19090`. Check `MAYA_POOL_PEER` is the front's address as the back sees it. |
| Changed layer split | `MAYA_SPLIT` must be the same on both nodes. |

Cache sizes: 44 GB on a 64 GB front node and 22 GB on a 32 GB back node. About 70 % is loaded at
start and it grows up to the cap, so allow a few minutes before the first answer.

## Logs

Both launchers stay in the foreground and also append to `$MAYA_ROOT/logs/` (`front-*.log`,
`back-*.log`). Set `MAYA_LOG_DIR` to put them elsewhere. The first start can take several minutes;
give `check_ready.py --timeout 900` on slow disks (the default is 240 seconds).

## Sources

- Engine: [mw00/project-maya](https://github.com/mw00/project-maya) tag `v1.2.48`
  (commit `580ba5b`), MIT and component licences. This repo ships no Maya source for this recipe.
- Weights: [peasantsmith/DeepSeek-V4.1-Flash-1214-Maya-GGUF](https://huggingface.co/peasantsmith/DeepSeek-V4.1-Flash-1214-Maya-GGUF)
  at revision `44a69fda788a7faacb54b71e49fdbe35244bcbaa`.
