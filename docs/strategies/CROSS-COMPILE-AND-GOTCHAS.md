# Cross-Compilation & Real-World Gotchas (Linux + Linux / Win + Linux)

Hard-won, silicon-verified notes from running mixed **Ampere (`sm_86`) + Blackwell (`sm_120`)** clusters on Ubuntu + CUDA 13.5.

---

## 1. Cross-Compiling `sm_86` and `sm_120` on One Machine

`nvcc` runs entirely on the **CPU** — it is a cross-compiler. The GPU installed in your build machine does **not** restrict which `sm_XX` targets you can build; only the **CUDA Toolkit version** matters (CUDA 13.0+ is required for Blackwell `sm_120`).

- **Keep headless inference nodes lean**: Install the full CUDA 13.5 Toolkit (`nvcc`) on just one Linux node (e.g., your worker), and keep your primary USB-booted inference node minimal with only the NVIDIA driver + a standalone `shared-cuda13/` runtime library folder (`libcudart.so.13`, `libcublas.so.13`, `libcublasLt.so.13`).
- **CRITICAL CPU ISA Trap when cross-compiling across Intel ↔ AMD**:
  - For binaries running **on the build host itself**: `-DGGML_NATIVE=ON` unlocks host-specific AVX2/FMA tuning.
  - For binaries copied **to a different CPU vendor** (e.g., building on Intel Core i5 for an AMD Ryzen host): **ALWAYS set `-DGGML_NATIVE=OFF`** so the compiler emits portable x86-64 AVX2 instead of vendor-specific instructions that crash with `SIGILL`.
- **Avoid 20-minute FlashAttention compile explosions**:
  - In `llama.cpp`, `GGML_CUDA_FA_ALL_QUANTS=ON` (or `GGML_CUDA_FA_QUANTS=all`) compiles 64 KV combinations.
  - Instead pass only the KV pairs you actually use:
    ```bash
    -DGGML_CUDA_FA=ON \
    -DGGML_CUDA_FA_ALL_QUANTS=OFF \
    -DGGML_CUDA_FA_QUANTS="q4_0-q4_0;q8_0-q8_0;q4_1-q4_1;q8_0-q4_0;f16-f16;bf16-bf16"
    ```

---

## 2. GCC 15 Gotchas (Ubuntu 26.x / Modern Toolchains)

1. **`constexpr` lambda capture miscompilation in Strata `generate.cpp`**:
   - Under GCC 15, capturing an enclosing `constexpr uint32_t kSlice = 16` by `[&]` inside a lambda can evaluate `std::min(kSlice, rows - off)` incorrectly during DFlash2 SHM draft feedback, causing `cudaMemcpy2D: invalid argument`.
   - **Fix**: Declare `static constexpr uint32_t kS = 16u;` *inside* the lambda and use an explicit ternary `(rows - off) < kS ? (rows - off) : kS`.
2. **CUDA host compiler mismatch**:
   - If `nvcc` rejects system `g++-15`, explicitly pass `-DCMAKE_CUDA_HOST_COMPILER=/usr/bin/g++-13` to CMake.

---

## 3. Strata `v0.2.42+` Desktop `systemd-oomd` Cold-Start Throttling

- On Ubuntu hosts with an integrated GPU (e.g., AMD Ryzen iGPU) and active `systemd-oomd`, Strata `v0.2.42`'s `oomd_pacer.py` automatically lowers priority (`nice +5`) and pauses weight loading repeatedly whenever page-cache pressure crosses 35–44%, turning a **19-second** cold start into **>130 seconds**.
- **Fix**: On dedicated inference nodes with ample RAM (e.g., 60+ GiB), export both flags in your launch script:
  ```bash
  export STRATA_ENGINE_NICE=0
  export STRATA_OOMD_PACER=0
  ```

---

## 4. Shared CUDA 13 Runtime Hygiene on Minimal Nodes

- Never point multiple engine scripts (`maya`, `strata-tunnel`, `llama.cpp`) at an old versioned folder like `basalt-v0.10.0/cuda-lib/` — deleting the old engine will break every other CUDA engine on the machine.
- Extract runtime `.so` files into a single version-neutral `/mnt/nvme/engines/shared-cuda13/` directory, deduplicate `.so.13 -> .so.13.x.y` symlinks (saves ~560 MB), and reference `shared-cuda13` everywhere.

---

## 5. Zero-VRAM Native Vision on Tight Dual-12 GB Splits

- When dual-GPU layer splitting fills 90%+ of both cards at `256K Q8_0 KV`, loading a 1.6 GB `mmproj` vision projector onto GPU will OOM.
- Pass `--mmproj <path> --no-mmproj-offload` in `llama.cpp` (commit `237d044+` includes `muse-glimmer-1.5` vision & `#35808` long-context chat-template speedup) to run the vision encoder on CPU RAM with **0 MiB VRAM overhead**.
