# Strata-Tunnel v0.8.0 — Quasi-Final Architecture: `Win + Linux + Linux` + Voice Cockpit

`v0.8.0` upgrades the local multi-PC AI cluster into a **Windows Control Plane + Linux Head + Linux Tail** architecture (`5070` headless Linux + `3060` Linux Server + low-power Windows MiniPC cockpit), paired with **`Basalt v0.10.0` (`Qwen4-35B-A3B-NVFP4`)**, a one-stop **`Cluster-Menu.cmd`**, and a **`60/40` Voice-Cockpit** (`OpenCode` + dual `nvtop` + live preview + `F9` local Whisper `large-v3-turbo`).

All documentation, configs, and scripts in this release have been **fully sanitized** with generic placeholders.

## Highlights

### 1. Headless Dual-Linux Compute Nodes over 5GbE (`MTU 1500`)
- **Primary (`head`, RTX 5070 12 GB + 64 GB DDR5)**: Ubuntu on external USB OS drive (`multi-user.target`, **`0 MiB` idle VRAM**, **`~1 W`** P8 / Gen 1 idle, ramps to **Gen 4 x16** under load), models & engines strictly on internal NVMe (`/mnt/nvme4`, `/mnt/nvme3`), `/tmp` on `tmpfs`.
- **Secondary (`tail`, RTX 3060 12 GB + 32 GB DDR4)**: Ubuntu Server handling ComfyUI (`Qwen-Image` / `LTX`), YuE2 music, standalone Qwen4, or dual-host tail workloads via existing `gpu-guard.py` mutex.
- **Direct 5GbE Link**: `10.77.0.1/30 ↔ 10.77.0.2/30` (`MTU 1500`), **`0.35–0.42 ms`** avg RTT, **`540–592 MB/s`** `rsync` throughput, bidirectional passwordless `ed25519` SSH.

### 2. `Basalt v0.10.0` + `Qwen4-35B-A3B-NVFP4` on Linux RTX 5070 (Zero `sudo`, Zero USB Writes)
- Copied `cuBLAS 13.11.0` directly from the `3060` node over 5GbE (`~2 s`) into `/mnt/nvme4/engines/basalt-v0.10.0/cuda-lib/` and locked Python dependencies on NVMe with standalone `uv sync --frozen` (`basalt doctor: no problems found`).
- Tuned config: `--max-context 262144 --kv nvfp4 --ple-io ram --drafter dflash2 --reasoning-budget-tokens 4096 --vram-reserve-mib 300`.
- **Load**: `37.8 GiB` in **`8.0 s`** (`cuda0=9.7 GiB`, `ram=17.4 GiB`, `n-gram table=10.7 GiB`, **`0.0 GiB` on SSD**), `26–27 GiB` RAM free.
- **Benchmarks (RTX 5070 12 GB Linux)**:
  - **`code-512`**: **`370.7 tok/s`** decode (`1.78 s`, `+10.7%` vs default `reserve=544`)
  - **`code-1024`**: **`423.2–426.7 tok/s`** decode (`2.55 s`)
  - **`prefill-long` (12,636 tokens)**: **`15,563.5 tok/s`** prefill (`< 0.8 s`)

### 3. One-Stop `Cluster-Menu.cmd` (`cockpit/`)
- Declarative `profiles.example.toml` + `launch.py` + interactive `cluster_menu.py`.
- Reuses `gpu-guard.py` on `3060`, cleans remote `tmux` sessions, waits for VRAM clear, maps `127.0.0.1:18080` (LLM) and `127.0.0.1:18188` (ComfyUI).
- Ready modes: `5070 Basalt Qwen4 + 3060 ComfyUI`, `5070 Basalt solo`, `3060 ComfyUI`, `3060 PolyStrata Qwen4`, `3060 YuE2`, and `idle` (cleanly drops `5070` to `0 MiB` and `3060` to `1 MiB`). Placeholders reserved for `DUAL Maya`, `DUAL Qwen 3.8 Flash`, and `5070 Mistral 5 Nano`.

### 4. Voice-Cockpit (`60/40` Split + `F9` Push-to-Talk)
- **Left 60% (`Windows Terminal`)**: `OpenCode 1.19.6` (`--continue` auto-resume) over side-by-side native `3060 nvtop` | `5070 nvtop`.
- **Right 40% (`Edge --app` + `FastAPI/SSE`)**:
  - Top: Live **Basalt stats** (`127.0.0.1:18080/`) with one-click toggle to `目录树`.
  - Middle: Smart preview with live `.html` rendering (`源码/预览` toggle), single-pass syntax highlighting, Markdown, images, and arbitrary URL `iframe`.
  - Bottom: Live SSE **voice status bar** + wrapped clickable **OpenCode session switcher** (up to 20 sessions).
- **Zero-Copy / Zero-Delete Preview**: Built-in `/browse?dir=...` dark directory explorer and `/view-abs?path=...` in-place media/HTML viewer; query-string `/api/push-file?path=...` and `/api/push-url?url=...` eliminate PowerShell 5.1 JSON quoting failures.
- **Local Voice Direct Control**: `faster-whisper large-v3-turbo` (`cpu`, `int8`, `cpu_threads=8`, `vad_filter=True`, `beam_size=5`, `language="zh"`, domain `initial_prompt`, isolated `transcribe(audio_np) -> str` hook) injecting directly into OpenCode TUI (`/tui/append-prompt` + `/tui/submit-prompt`) without stealing focus.
- **Smart Permissions**: `opencode.example.json` allows routine work (`*`, `external_directory`, `edit`, `read`) while keeping `ask` confirmation for destructive/delete commands.

## Full Guide
- [Win + Linux + Linux & Voice-Cockpit Guide (zh-CN)](docs/guides/v0.8.0-win-linux-linux-cockpit.md)
