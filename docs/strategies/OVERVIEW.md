# Strata-Tunnel v1.0 Strategy Playbook & Scope Boundary

Starting with **`v1.0.0`**, **Strata-Tunnel** is deliberately scoped as a **strategy playbook, dual-host transport protocol/patch reference, and runnable preflight check suite** — **not** a monolithic all-in-one bundle.

## 1. Strict Repository Separation (Zero Monorepo Coupling)

| Concern | Repository | How It Connects |
| --- | --- | --- |
| **Multi-host inference strategies, SHM/TCP transport patches, runnable preflight/doctor checks** | **Strata-Tunnel** (this repo) | Core reference & diagnostics |
| **Visual desktop launcher, OpenCode workspace, adaptive 1/2/3+ GPU monitor, voice, Blender/ComfyUI MCPs** | **Independent `Cockpit` repo** | Declared in [`ecosystem.json`](../../ecosystem.json); pulled independently via `python fetch-companion.py cockpit` |
| **Bounded browser CDP sandbox MCP (web research delegation)** | **Independent `EarthDive` repo** | Declared in [`ecosystem.json`](../../ecosystem.json); pulled independently via `python fetch-companion.py earthdive` |

Neither `Cockpit` nor `EarthDive` is merged into `Strata-Tunnel`. Each repository keeps its own release cycle, tests, and privacy boundaries.

---

## 2. Why We Do NOT Promise Script-Level Cross-Version Auto-Recompilation

Upstream inference engines (**Strata**, **Project Maya**, **Basalt**, **llama.cpp**) ship breaking C++ internal changes almost daily.

- **What scripts CAN do reliably**:
  1. Reproduce a **pinned upstream commit** (e.g., `patches/strata-v0.2.28-worker.patch` against `e654c315`) and verify patch cleanliness (`build-shm-engine.cmd check-patches`).
  2. Run **environment, hardware, network, and compiler preflight checks** (`checks/preflight-check.py`, `tunnel-doctor.py`, `maya-doctor.py`).
  3. Cross-compile clean upstream repos (like `llama.cpp`) for multiple GPU targets (`sm_86`, `sm_120`) from a single CUDA 13.5 host.
- **What scripts CANNOT do reliably**:
  - Automatically forward-port invasive C++ worker patches across arbitrary future upstream versions without merge conflicts or ABI breakage.
- **Recommended workflow**:
  1. Run `python checks/preflight-check.py --head <host1> --tail <host2>` first.
  2. Pick the strategy below that matches your hardware — prefer **upstream native support** (Basalt / Strata / llama.cpp RPC) whenever available, and reach for custom `Strata-Tunnel` patches only when upstream lacks the specific split you need.
  3. When porting a patch to a newer upstream commit, hand the patch file + preflight JSON + compiler error directly to your coding agent rather than fighting a brittle shell script.

---

## 3. Strategy Selection Matrix (Consumer 12 GB + 12 GB Reference)

| Strategy | Topology | Best For | Key Tradeoff |
| --- | --- | --- | --- |
| **A. Solo Head Fast Path + Dedicated Worker** | Head = Basalt / Strata (`256K`); Worker = ComfyUI / Blender | Daily coding, 35B–95B MoE + parallel image/video/3D | Zero network hop (350+ tok/s on 35B-A3B); Worker GPU stays 100% free |
| **B. Dual Layer-Split RPC + CPU Vision** | `llama.cpp` Head (`sm_120`) + Worker RPC (`sm_86`) over 5GbE | 30B Q4_K_XL at full `256K Q8_0 KV` + DFlash + native vision | Offload `mmproj` to CPU (`--no-mmproj-offload`) for 0 VRAM cost; ~55 tok/s |
| **C. Decoupled Dual-PC (Scheme B)** | Head = 95B MoE in RAM+VRAM (FP8 KV); Worker = `RPC0` Vision | Multimodal 95B MoE without cross-link expert thrashing | +50% decode & 5× prefill vs naive layer-splitting on 5GbE |
| **D. Strata-Tunnel SHM/TCP Split** | Head + Worker (`31/17` cut, `k8v4`, `DFlash2`, CPU Vision) | Qwen3.8-Flash-Next with zero SSD expert spill | Requires pinned Strata worker build; 88+ tok/s on 5GbE |
| **E. Project Maya Dual Part/Front** | Head Part (`11..39`) + Worker Front (`0..10`) + NVMe Engram | 100B+ DS4-class MoE models (`128K` ctx) | High RAM/NVMe throughput required; ~22–24 tok/s hot decode |
