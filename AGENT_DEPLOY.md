---
name: strata-tunnel-deploy
description: Deploy and tune a local LLM server on one or two consumer PCs with this repository - probe the hardware, pick engine and model, download with verification, write profile.toml and run it in the foreground. Use when asked to set up, start, check or tune a local model with Strata-Tunnel.
---

# Deployment guide for a local AI agent

Follow the steps in order, from the repository root. Report the output of each check. If a check
fails, stop and say what failed.

## Rules

- **Ask before**: downloading engines or weights, installing system packages, changing systemd or
  the firewall, starting or stopping any model server, and opening a port beyond `127.0.0.1`.
- Never kill a process or a tmux session you did not start, even if it holds the GPU or the port.
  Tell the user what is using it instead.
- Never print or commit an API key, and never commit `profile.toml` or `config.env`.
- `profile.toml` is the only place to change settings ([contract](PROFILE_SPEC.md)).
- Launchers stay in the foreground. If the user wants them in the background, the user's own tool
  (tmux, Cockpit, systemd) does that.
- A plan with `"tested": "none"`, or `TODO(verify-on-host)` in a recipe, means it has never been run
  on real hardware. Tell the user before relying on it.

## Floor & thinking policy

- Context at least **64K** (128K or 256K when memory allows), output at least **16K**.
  `profiles.py check` enforces the floor.
- **Native thinking truncation (Maya only — no external MCP or SSE proxy):**
  - **Project Maya (`maya-ds4` v1.2.48 and `mayaengine` v2.0.4)**: enable native hard truncation
    (`thinking_budget = 4096` baseline; `0` or omitted = uncapped; optional `reasoning_effort`).
  - **Basalt / Strata / PolyStrata / `llama.cpp`**: **never** truncate thinking; omit
    `thinking_budget` and keep free thinking.
- Start conservative so the first launch works, then tune.

## Quick hardware sizing & knowledge map (for answering user questions directly)

When the user asks "what should I deploy on my hardware?" or any deployment question, **run step 1
(`probe.py`) and step 2 (`plan.py`) first** whenever you have shell access so recommendations match
exact VRAM, RAM, compute capability, driver, glibc, disk, NIC, and toolchain. Use this summary to
explain trade-offs before running anything:

| Hardware profile | Recommended engine & version | Models | Notes |
| --- | --- | --- | --- |
| 1 PC, Blackwell (`sm_120`/`121`, 12 GB+), 32–96 GB+ RAM | **Basalt `v0.12.0`** (prebuilt) | Qwen4 (32 GB+), Mistral 5 Nano (64 GB+), Hy4.1 STQ (64–96 GB), Hy4.1 NVFP4 (96 GB+) | Fastest single-card Blackwell path; free thinking |
| 1 PC, NVIDIA `sm_75+` (e.g. RTX 3060/3090/4090, 12–24 GB), 16–64 GB RAM | **PolyStrata `v0.2.20-poly.20`** or **Strata `v0.2.49`** | Qwen4 (`UD-Q3_K_XL` 16–24 GB, `UD-Q4_K_XL` 32 GB+); Mistral 5 Nano (48–64 GB+); Muse-Glimmer (32 GB+) | Prebuilt binaries fetched by `setup_strata.sh`; free thinking |
| 1 PC, NVIDIA `sm_70+`, 48–64 GB+ RAM, has `cmake`+`g++`+`nvcc` | **MayaEngine `v2.0.4`** (source build) | Mistral 5 Nano Maya-S (48 GB+), Hy4.1-Flash Maya-XS (64 GB+) | Restores Mistral 5 Q8 KV; clients MUST pass `max_tokens >= 16384`; native thinking budget |
| 2 PCs, one model (12 GB+64 GB front, 12 GB+32 GB back, 285 GB NVMe each, 2.5GbE+) | **Project Maya `v1.2.48`** *(locked dual)* | DeepSeek-V4.1-Flash-1214 Maya-XS (text only) | Only dual-PC Maya path (`v2.0.4` multi-GPU is single-host TP only); native thinking budget |
| 2 PCs, one model (12 GB+24 GB front, 12 GB+16 GB back) | **`llama.cpp` RPC `b13800`** *(locked dual)* | Muse-Glimmer-1.5-30B | Only dual-PC llama.cpp path; free thinking |
| 2 PCs, two models (max 2 agents) | **`dual-agent:<primary>+<subagent>`** | e.g. Basalt Mistral 5 (front `:8080`) + PolyStrata Qwen4 (back `:8081`) | Loopback + SSH tunnel by default, or `--lan` direct with API key |

Where every detail lives in this repo:
- Exact versions, commits, SHA-256 checksums, RAM/VRAM thresholds: [catalog/catalog.json](catalog/catalog.json)
- `profile.toml` fields, `ST_*` injection precedence, LAN direct vs loopback, `/v1/models` verification: [PROFILE_SPEC.md](PROFILE_SPEC.md)
- Per-engine build/setup, flags, tuning playbooks, and known pitfalls: [recipes/README.md](recipes/README.md) and each `recipes/<engine>/README.md`
- Common FAQs:
  - **Slow or blocked Hugging Face downloads:** set `HF_ENDPOINT=https://hf-mirror.com` before `agent/stage.py` or `download_weights.sh` (SHA-256 verification still runs).
  - **Windows host:** all recipes target Linux x86-64 (use a Linux PC or WSL2 with NVIDIA CUDA); `probe.py` still runs on Windows to report host specs.
  - **No compiler on single-PC MayaEngine:** `v2.0.4` is source-only; pick Basalt `v0.12.0` / Strata `v0.2.49` / PolyStrata `v0.2.20-poly.20` (all prebuilt), or see upstream `v2.0.3` prebuilt installers.
  - **Dual-host architecture:** only Project Maya `v1.2.48` (DS4) and `llama.cpp` RPC `b13800` (Muse) split one model across two PCs; all other engines are single-PC only.

## 1. Probe (read only)

```bash
python3 agent/probe.py --out .sidecar/front.json
# a second PC: run it from here over SSH (or run it there with --name <alias> and copy the file)
ssh <alias> python3 - --name <alias> < agent/probe.py > .sidecar/back.json
```

On Python 3.10 (Ubuntu 22.04), `agent/profiles.py` also needs `python3-tomli` on each machine that
uses it.

## 2. Plan

```bash
python3 agent/plan.py --probe .sidecar/front.json                              # one PC
python3 agent/plan.py --probe .sidecar/front.json --probe .sidecar/back.json   # two PCs
```

Show the user the `plans` (the first is recommended) with their `warnings`, and why the others were
`rejected`. Ask which one to use.

| Plan id | Recipe |
| --- | --- |
| `basalt-*` | [recipes/basalt](recipes/basalt/README.md) |
| `polystrata-*`, `strata-*` | [recipes/strata](recipes/strata/README.md) |
| `llamacpp-rpc-*` | [recipes/strata/rpc-llamacpp](recipes/strata/rpc-llamacpp/README.md) |
| `maya2-*` | [recipes/maya-v2-single](recipes/maya-v2-single/README.md) |
| `maya-ds4-dual` | [recipes/maya-v1.2.48-ds4](recipes/maya-v1.2.48-ds4/README.md) |
| `dual-agent:<primary>+<subagent>` | the two recipes of those ids |

Read that recipe's README now: it lists what the machine needs and what has not been tested.

## 3. Write the profile

```bash
python3 agent/plan.py --probe .sidecar/front.json [--probe .sidecar/back.json] \
    --pick <plan-id> --write-profile profile.toml
```

By default every server listens on loopback only (with a tunnel for the sub-agent). If the user
wants other PCs to connect directly, add `--lan`: servers bind `0.0.0.0` and require a key file.
Ask first, then on each serving PC create the key and firewall the port
([network options](PROFILE_SPEC.md#网络访问)).

Ask the user for every `<...>` listed under `to_fill` (addresses, and paths on the back PC),
edit `profile.toml`, then:

```bash
python3 agent/profiles.py check profile.toml
```

With two PCs, copy `profile.toml` to the back PC and check that `ST_REPO` there is right.

## 4. Download (ask first, and say the size)

```bash
python3 agent/stage.py <choice-id> --dry-run
python3 agent/stage.py <choice-id>
```

For `dual-agent:<primary>+<subagent>`, run it with `<primary>` on the front PC and with `<subagent>`
on the back PC. Downloads resume; a SHA-256 mismatch stops with an error. Never skip verification.
The default destination `~/strata-deploy` matches the paths in the profile; with `--dest`, change
them there. For Strata, PolyStrata and DS4 there is little or nothing to stage: their scripts in
step 5 download the weights.

## 5. Set up or build (ask first)

Load the step's values first, on the machine that runs the step (`N` counts from 0 in the profile):

```bash
eval "$(python3 agent/profiles.py env profile.toml --step N)"
```

| Recipe | Then run |
| --- | --- |
| basalt | `recipes/basalt/scripts/setup_basalt.sh` |
| strata | `recipes/strata/scripts/setup_strata.sh` (also downloads the model) |
| rpc-llamacpp | `recipes/strata/rpc-llamacpp/scripts/build_llamacpp.sh`, on both PCs |
| maya v2.0.4 | `recipes/maya-v2-single/scripts/install_maya.sh` (clones & builds `maya-core` with CUDA) |
| DS4 | see below |

**DS4**, in `recipes/maya-v1.2.48-ds4/`: `scripts/preflight.sh front` and `back` (last line
`PREFLIGHT OK`), `scripts/build_maya_ds4.sh` on both PCs, then on the front PC
`scripts/download_weights.sh` (about 265 GB), `scripts/pack_model.sh`, and
`BACK_SSH=<alias> BACK_MODEL_DIR=<MODEL_DIR of the back step> scripts/sync_to_back.sh`.
Before starting, make sure port 19090 on the back PC is firewalled to the front PC only
([rules](recipes/maya-v1.2.48-ds4/README.md#network-and-security)).

## 6. Start (ask first)

Check the GPUs are free (`nvidia-smi --query-gpu=memory.used --format=csv,noheader` below 500 MiB).
Start the steps in the order of the profile, each in a terminal that stays open on its `host`, and
wait for its `wait_port` before the next:

```bash
python3 agent/profiles.py exec profile.toml --step 0
```

Do not run this through a tool call that waits for the command to finish: it never exits.
For a loopback dual-agent profile, then open the tunnel listed in it:
`ssh -N -L 127.0.0.1:8081:127.0.0.1:8081 <back-alias>`.

## 7. Verify

```bash
python3 agent/profiles.py verify profile.toml
```

Every `model_id` and `context` must be `OK`. `Unverified` (MayaEngine v2.0.4) is not a pass: say so.
Then send one real request to each endpoint and check the answer. On a LAN profile add
`-H "Authorization: Bearer $(cat <key file>)"`. With MayaEngine, `max_tokens` must be 16384 or more.

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model": "<model_id>", "messages": [{"role": "user", "content": "What is 17+25?"}], "max_tokens": 16384}'
```

For DS4, `python3 recipes/maya-v1.2.48-ds4/scripts/check_ready.py` does the same and must print
`READY`. An open port alone is not success.

## 8. Tune

Edit `profile.toml`, stop that step, start it again, verify again. Change one knob at a time. Each
recipe README has its own table; the common knobs:

| Knob | Turning it up | Costs | Turned too far when |
| --- | --- | --- | --- |
| `context` | longer history | KV memory, fewer experts on the GPU | load fails with out of memory, or decode slows |
| `thinking_budget` (Maya only) | longer reasoning (`0` = uncapped) | time to first answer, output room | answers cut off, long silent start |
| `reasoning_effort` (Maya DS4) | soft prompt hint (`none`/`low`/`medium`/`high`/`1..100`) | does not hard-brake DS4 on its own | `> 100` rejected; pair with `thinking_budget` |
| SSD expert cache (`MAYA_SSD_CACHE`) | fewer SSD reads | RAM | `free -h` near zero, swapping, process killed |
| split point (`MAYA_SPLIT`, `LLAMA_TENSOR_SPLIT`) | more work on that GPU | its VRAM | that card is full while the other is not |
| KV quantisation (`*_KV`) | fewer bits save VRAM | precision | worse answers in long sessions |
| tail skip (`MAYA_DS4_*_SKIP_W`) | faster decode | exactness | worse answers on the same prompts |
| threads / batch (`STRATA_THREADS`, `LLAMA_BATCH`) | faster CPU or prompt work | contention, VRAM | lower tok/s, out of memory |

Metrics to read: tokens per second, `nvidia-smi` memory on every GPU, `free -h`, `vmstat 1` (si/so),
and the engine's log.

## 9. Stop

Press Ctrl+C in the terminals, front first. Check the GPUs are back under 500 MiB.

## When something fails

| Symptom | Do this |
| --- | --- |
| `set <NAME>` | The step env in the profile lacks it; compare with the [examples](PROFILE_SPEC.md). |
| `no ... binary` or `no model` | Step 4 or 5 did not run on this machine. |
| Out of memory at load | Lower `context` (not below 65536), raise the VRAM reserve, check no other process holds the GPU. |
| `profiles.py verify` says `Mismatch` | Something else serves that port, or the profile was edited without a restart. |
| DS4 front cannot connect | Back not listening, wrong `MAYA_BACK_IP`, or `MAYA_POOL_PEER` is not the front's address. |
| DS4 process vanishes during loading | `systemd-oomd`: run `scripts/check_oomd.sh` and read `journalctl -u systemd-oomd`. |
| A request with an image fails | Expected for DS4 and MayaEngine. |
| Anything else | Read the newest log and quote the error. |
