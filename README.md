# Strata Tunnel (`v1.0.0`)

<img src="assets/strata-tunnel-logo.png" alt="Strata Tunnel logo" width="184">

> **`v1.0.0` 架构解耦宣言（Strategy + Protocol + Checks Only）**
>
> 自 **`v1.0.0`** 起，`Strata-Tunnel` 彻底告别大杂烩单体仓库，只聚焦三件核心事情：
> 1. **跨机推理策略库**（[docs/strategies/OVERVIEW.md](docs/strategies/OVERVIEW.md) · [CROSS-COMPILE-AND-GOTCHAS.md](docs/strategies/CROSS-COMPILE-AND-GOTCHAS.md)）：面向消费级双卡/三机（`Win + Linux + Linux` / `Linux + Linux`）的切层、解耦双机、零显存 CPU 视觉与交叉编译策略。
> 2. **双机传输协议源码与锁定基线补丁**：`shm_channel.hpp` / `tcp_channel.hpp` / `strata_bridge.cpp` / `strata_tunnel_worker.hpp` / `patches/`（**明确边界**：仅保证锁定上游基线的补丁复现，不承诺用脆弱脚本自动跨大版本重编每日更新的上游引擎）。
> 3. **开箱即用的可运行体检脚本**：
>    - 通用跨机预检 + 策略匹配：`python checks/preflight-check.py --head <ssh_host1> --tail <ssh_host2>`（支持 `--local-only`、`--simulate`、`--json` 供 AI 助手直读）
>    - Qwen 双机自动配额与体检：`python tunnel-doctor.py`
>    - Project Maya 双机链路与 Pack 校验：`python maya-doctor.py`
>
> **独立伴生生态仓库（不再合并进本仓）**：旧版内嵌的 `cockpit/` 目录已于 `v1.0.0` 移除。可视化中控台、语音、Blender/ComfyUI MCP 与浏览器协作 MCP 均作为独立仓库维护，详见 [`ecosystem.json`](ecosystem.json)，可按需独立拉取到 gitignored 的 `.companions/`：
> ```bash
> python fetch-companion.py --list          # 查看独立生态仓库列表
> python fetch-companion.py cockpit         # 独立拉取 AI Cockpit 控制面
> python fetch-companion.py earthdive       # 独立拉取 EarthDive 浏览器协作 MCP
> ```

---

Strata Tunnel runs one Strata / Project Maya MoE model across two CUDA 13+ hosts (**Windows + Linux** and **Linux + Linux** starting in `v0.7.0`; `v0.6.0` is the last `Win + Win` release).
Each worker executes a contiguous layer range with stage-local target KV and
expert weights. Qwen uses local shared memory (Win32 on Windows / POSIX `shm_open` + `pthread` on Linux) and an external TCP bridge (`strata_bridge`).
Project Maya (`DeepSeek-V4.1-Flash`) uses its own native part/front TCP split with SSH-orchestrated remote worker deployment.
The [Qwen resident API](#dual-host-vision-api) supports
configurable layer splits (`cut`), context/KV settings, per-host expert
placement, optional vision (CPU-offloaded on Head, 0 VRAM cost) and DFlash2, a separate monitor, and one-click
preflight + auto-sizing via `tunnel-doctor.py`.

The Strata workers are built from [Strata v0.2.28](https://github.com/Niko1221/Strata/releases/tag/v0.2.28)
at `e654c315` (`strata 0.1.75.0`). Qwen uses bridge protocol v9 (with per-host dynamic RAM↔VRAM expert
swaps `adapt=4x32`, PCIe DMA miss sharing, multi-core CPU expert pools, DFlash2 `spec_width=2..8`
with prefill prompt-tap ingestion, vision-history DFlash2 decode, full `/metrics` observability
including `hit_rate`, `pcie_share`, `ram_blobs`, `file_blobs`, `peer_wait_ms`, `adapt_blocked_ms`,
`ms_per_window`, `avg_unique_experts_per_layer`, and opt-in speed modes via `--route-prior` /
`--route-tail-skip`) and Hy4 uses H4L3.

| Model family | Released dual-host support |
| --- | --- |
| **Mistral 5 Nano (`NemoChonk-Nano-95B-A7B-Preview` · llama.cpp 解耦双机)** | **v0.7.5 Win + Linux（最新主推）**：专为 **Unsloth `UD-Q4_K_XL`（`49.71 GB` 无损 MXFP4 专家 + 内置 Mistral v15 模板）** 打造的**解耦双机方案**（`serve-nemochonk-dual.py` + `llamacpp_dual_monitor.py`）：主卡 5070 独占 95B 主模型（`--device CUDA0` + `-fit off -cmoe --moe-cache-mib 3264 --moe-cache-cpu-share 0.90 -lm dio`，128K 原生 FP8 KV `-ctk f8_e4m3 -ctv f8_e4m3` 仅占 `~640 MiB`），从机 3060 Linux 经 5GbE `RPC0` 专职承载 **`3.14 GB` BF16 视觉头（`--mmproj-device RPC0 --image-max-tokens 3025`，主卡 0 显存/0 内存损耗）**。实测纯文本 **`37.7–44.5 tok/s`**、预填充 **`890+ tok/s`**（相对传统 `--rpc` 切层 Decode `+50%`、Prefill **`5×`**），原生 `--jinja` 开箱支持 `tool_calls`、`reasoning_content` 拆分与 3060 读图，配套 `:8765` 双机实时监控页。 |
| **DeepSeek-V4.1-Flash-1214 (Project Maya)** | **v0.7.0 / v0.7.5 Win + Linux**：全面支持 **DeepSeek-V4.1-Flash-1214**（Unsloth `UD-IQ1_M` + `IQ4_NL` Engram / `AtomicChat` `Q3_K` Engram 补丁 `patches/maya-engram-q3k.patch`），支持 **MoE 专家落高速 NVMe + 103 GB Engram 经 `e_drive` 分离挂载**、`Scheme A 11:29`、`DSpark-XS2`、`--experts 5`、`--ram-skip-w` + `--disk-skip-w`；`v0.7.5` 在 `maya_3060_front_shim.py` 新增 `MAYA_PEER_*` 环境变量透传，实测升级 **Project Maya `v1.2.22`** + 双边 **`MAYA_DS4_LANE_PAR_QUANT=1`** 较 `v1.2.9` 全线再提速 **`+26.6% ~ +40.4%`**（热态代码 **`23.87 tok/s`**，3.5K 长文 Decode **`21.25 tok/s`**）。 |
| **Qwen3.8-Flash-Next (Strata v0.2.28)** | **v0.7.0 Win + Linux**：原生 POSIX `shm_channel.hpp` + `tcp_channel.hpp` + Linux `strata_bridge` & `strata` (`sm_86`) + Linux `:8765` 双机网页监控（`monitor.py`）。`31/17` 切分（`1536/2304E`、`DFlash2 w4·0.7`、`route_prior=1.5`、**Vision ON** 走 Head CPU 零显存占用、双机 0 SSD 读盘）实测 **`70.9–98.9 tok/s` decode**（wall `63.9–89.7 tok/s`，TTFT `0.79–0.81 s`）。 |
| Hy4 Flash | **SQ-96 text API** on Windows CUDA, pipelined prefill, prefix reuse, Q8/FP16 KV and optional DFly2. |
| Edge0 120B / 145B | **v0.5.1 experimental**: Windows CMD dual-host resident OpenAI API (`start-edge0-dual.cmd` + `serve-edge0-dual.py`) with built-in `/status` live monitor UI and `/capabilities`. Engineering pipeline runs stably (`33–43 tok/s` across 24 turns on 5070 + 3060 5GbE), **but real-world PRISM-9 Round 1 quality is not ideal** (no light reflection or refraction). |

[v0.8.0 Win+Linux+Linux 与语音中控台指南](docs/guides/v0.8.0-win-linux-linux-cockpit.md) · [v0.8.0 Release Notes](RELEASE-NOTES-v0.8.0.md) · [Mistral 5 Nano 解耦双机 + 视觉头部署指南 (v0.7.5)](docs/guides/nemochonk-decoupled-dual-pc.md) · [Project Maya 双机详细部署、实测与调优报告](README-MAYA-DUAL.md) · [Hy4 CMD setup](docs/deployment.md#hy4-windows-双机) · [技术报告：Qwen → Hy4、状态交换和网络实测](docs/deployment.md#双机技术报告) · [Edge0-145B 双机实测与 PRISM-9 复盘](https://www.parisberries.com/zh-hans/articles/strata-tunnel-v051-edge0-dual-host-2026-12-08/)

---

### v0.8.0（准终极形态）：`Win + Linux + Linux` 集群 · `Basalt v0.10.0` (`423 tok/s`) · 一站式菜单 · Voice-Cockpit

`v0.8.0` 将三机拓扑正式推进到 **Windows 轻量控制面 + Linux 主力节点（RTX 5070 无头）+ Linux 副节点（RTX 3060 Server）**，并附带完全脱敏的 [`cockpit/`](cockpit/) 控制面套件与可网页化的完整文档：

- **双机彻底无头化（5GbE `10.77.0.1/30 ↔ 10.77.0.2/30`，MTU 1500，`0.35–0.42 ms`）**：`5070` 外接 USB 启动 Ubuntu（`multi-user.target` 空载 **`0 MiB`** / **`~1 W`**，推理满血 **`Gen 4 x16`**），模型/引擎/缓存严守内置 NVMe（`/mnt/nvme4`），`/tmp` 为 `tmpfs`。
- **`Basalt v0.10.0` + `Qwen4-35B-A3B-NVFP4`（零 `sudo` 部署）**：经 5GbE 从 `3060` 复用 `cuBLAS 13.11.0`，独立 `uv sync --frozen` 通过 `basalt doctor` 全绿；`--max-context 262144 --kv nvfp4 --ple-io ram --drafter dflash2 --reasoning-budget-tokens 4096 --vram-reserve-mib 300`，**`8.0 s`** 加载（`0.0 GiB` SSD 读盘），实测 **`code-512` `370.7 tok/s`**、**`code-1024` `423.2–426.7 tok/s`**、**`12.6K` 长预填充 `15,563.5 tok/s`**。
- **一站式菜单 `cockpit/Cluster-Menu.cmd`**：统一调度 `5070 Basalt + 3060 ComfyUI`、`5070` 单机、`3060` ComfyUI / YuE2 / PolyStrata 与 `idle` 清场（双机显存归零），预留 `DUAL Maya`、`DUAL Qwen 3.8 Flash`、`5070 Mistral 5 Nano`。
- **Voice-Cockpit（左 60% / 右 40% + `F9` 本地语音直控）**：左侧 `OpenCode 1.19.6`（`--continue` 自动续聊 + 删除才确认权限）叠加原生双机 `nvtop`；右侧默认嵌入 `Basalt` 监视页（可切目录树）、零拷贝原地预览（`/browse` + `/view-abs` + `.html` 渲染）、SSE 语音状态条（`faster-whisper large-v3-turbo`）与可点击历史对话列表。

完整部署与实测见：[docs/guides/v0.8.0-win-linux-linux-cockpit.md](docs/guides/v0.8.0-win-linux-linux-cockpit.md) · [RELEASE-NOTES-v0.8.0.md](RELEASE-NOTES-v0.8.0.md)

---

### v0.7.5：Mistral 5 Nano (`NemoChonk-Nano-95B` Unsloth `UD-Q4_K_XL`) 解耦双机 + 3060 独立视觉头 + 双机监控

针对 2026-12-17/18 发布的 **Mistral 5 Nano (`NemoChonk-Nano-95B-A7B-Preview`)**，实测发现传统 `llama.cpp --rpc` 跨机切层会被 5GbE 同步与从卡带宽拖慢（Decode `~26.5 t/s`、Prefill `~175 t/s`，若叠加 `--moe-cache-fit` 跨网线动态换入专家更是直接跌至 `4–5 t/s`）。

`v0.7.5` 引入**解耦双机方案（Scheme B）**：
- **主节点（RTX 5070 12 GB + 64 GB DDR5）**：`--device CUDA0` 独占 95B `UD-Q4_K_XL` 主模型（无损原生 MXFP4 专家，`49.71 GB` 零读盘）+ `-fit off -cmoe --moe-cache-mib 3264 --moe-cache-cpu-share 0.90 -lm dio` + `128K` 上下文原生 **FP8 KV**（`-ctk f8_e4m3 -ctv f8_e4m3`，直接命中原生 FlashAttention 向量核、仅占 `~640 MiB`），纯文本 Decode 直冲 **`37.7–44.5 tok/s`**、Prefill **`890+ tok/s`**（相对传统 `--rpc` 提速 `+50%` Decode / **`5×`** Prefill）。
- **从节点（RTX 3060 12 GB Linux）**：通过 5GbE 直连 `ggml-rpc-server` 专职承载 **`3.14 GB` BF16 视觉编码器（`--mmproj-device RPC0`）**，主卡 **0 显存损失 / 0 内存损失**，读图享受 3060 GPU 加速。
- **开箱即用原生工具调用与思考拆分**：选用 [unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF](https://huggingface.co/unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF)（`UD-Q4_K_XL` + `mmproj-BF16.gguf`），原生内置完整 Mistral v15 模板，纯 `--jinja` 即支持 `finish_reason: "tool_calls"` 与 `reasoning_content` 拆分。
- **新增脚本与监控**：
  - 配置模板：`examples/nemochonk-dual.example.json`
  - 一键双机启停：`python serve-nemochonk-dual.py --config .local/nemochonk-dual.json`（停止加 `--stop`）
  - `:8765` 双机实时监控页：`llamacpp_dual_monitor.py`（同时显示主/从机显存、温度、功耗、内存、`tok/s` 实时曲线与兼容 `/metrics` JSON）
  - 完整部署与编译排错指南：[docs/guides/nemochonk-decoupled-dual-pc.md](docs/guides/nemochonk-decoupled-dual-pc.md)
- **附带升级**：`maya_3060_front_shim.py` 新增 `MAYA_PEER_*` 环境变量透传，支持 **Project Maya `v1.2.22`** 双边开启 `MAYA_DS4_LANE_PAR_QUANT=1`（实测 DS4-1214 较 `v1.2.9` 全线提速 `+26.6% ~ +40.4%`，避坑：`DS4_STORE_PIN=1` 与双机 `MAYA_DS4_GRAPHS=1` 请勿开启）。

---

### v0.7.0：首推支持双机 DeepSeek-V4.1-Flash-1214 & Win + Linux 双机 Strata Qwen3.8 + Vision

#### 1. 双机 DeepSeek-V4.1-Flash-1214（Project Maya · Win 5070 + Linux 3060 · 专家落高速盘）

- **原生支持最新 1214 版本**：
  - **Unsloth `UD-IQ1_M`**（分片 1–4 共 `130.21 GB` 为全部 15,360 个 MoE 专家，分片 5 `103 GB` 内置 `IQ4_NL` Engram，无需另下 Engram）；
  - **`AtomicChat` `IQ2_XXS-Engram-Q3_K`**（通过本仓 `patches/maya-engram-q3k.patch` 补齐 `Q3_K` Engram 支持）。
- **高速 NVMe + 大盘分离落盘（推荐）**：
  - 把专家分片 1–4 放高速盘（如 `D:/Models/ds4-1214-ud-iq1m/`），把 `103 GB` 分片 5 Engram 留在大容量副盘（如 `E:/Models/ds4-1214-ud-iq1m/`）并通过目录联接 `mklink /J D:\Models\ds4-1214-ud-iq1m\e_drive E:\Models\ds4-1214-ud-iq1m` 挂载。
  - 打包与 5GbE 同步（`maya-sync.py` 自动剥离 `e_drive/` 前缀并校验副机 `pack-info`）：
    ```powershell
    python upstream/project-maya/tools/ds4/pack_gguf.py --model D:\Models\ds4-1214-ud-iq1m --drafter D:\Models\dspark\dspark-xs2.json
    python maya-sync.py
    Start-Maya-Dual.cmd
    ```
- **实测成绩（5070 Win + 3060 Linux，128K ctx，`11:29`，`experts=5`，`disk_skip_w=0.25`，`ram_skip_w=0.15`）**：
  - 热态代码 **`23.07 tok/s`**（wall `21.54 tok/s`，TTFT `1.18 s`），热态长中文 **`20.87 tok/s`**（TTFT `1.09 s`），瞬时峰值 **`27.91 tok/s`**，VRAM 命中 **`89.53%`**，D 盘专家读盘等待仅 **`1.57 ms`**，E 盘 Engram 仅 **`0.40 ms/tok`**。

#### 2. Strata Qwen3.8-Flash-Next（Win 5070 Head + Linux 3060 Tail，含 Vision）

- **跨平台核心改动**：`shm_channel.hpp`（POSIX `shm_open` + 进程共享 `pthread_mutex/cond`）、`tcp_channel.hpp`（POSIX sockets）、`strata_bridge.cpp` / `CMakeLists.txt`（支持 Linux 原生编译与 `strata_bridge check`）、`resident_cluster.py`（支持 `tail_bridge_file` 部署 Linux ELF 版 `strata_bridge`）、`tunnel_config.py`（修复 Windows SSH 调 Linux `sh -lc` 引号拆分问题）。
- **Linux 从机编译步骤（以 Ubuntu + CUDA 13 + RTX 3060 `sm_86` 为例）**：
  ```bash
  # 1) 编译 Linux 版 strata_bridge 并自测
  cmake -S ~/strata-tunnel-linux -B ~/strata-tunnel-linux/build-bridge -G Ninja -DCMAKE_BUILD_TYPE=Release
  cmake --build ~/strata-tunnel-linux/build-bridge --target strata_bridge -j 4
  ~/strata-tunnel-linux/build-bridge/strata_bridge check   # 验收：输出检查全部通过

  # 2) 编译带 STRATA_TUNNEL_WORKER 的 Linux 版 strata (sm_86)
  cp ~/strata-tunnel-linux/shm_channel.hpp ~/strata-tunnel-linux/strata_tunnel_worker.hpp ~/strata-tunnel-linux/upstream/engine/include/
  printf 'add_compile_definitions(STRATA_TUNNEL_WORKER)\nadd_link_options(-L/usr/lib/gcc/x86_64-linux-gnu/15 -L/usr/lib/x86_64-linux-gnu)\n' > ~/strata-tunnel-linux/tunnel-defs.cmake
  cmake -S ~/strata-tunnel-linux/upstream/engine -B ~/strata-tunnel-linux/build-engine -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=86-real \
    -DCMAKE_CUDA_HOST_COMPILER=/usr/bin/g++-13 \
    -DCMAKE_PROJECT_INCLUDE=~/strata-tunnel-linux/tunnel-defs.cmake
  cmake --build ~/strata-tunnel-linux/build-engine --target strata -j 8
  ```
- **Windows 主机配置与启动**：复制 `examples/tunnel-qwen38-win-linux.example.json` 到 `.local/tunnel-qwen38-win-linux.json`，把上面编好的两个 Linux 二进制拉回 `artifacts/shm-engine-linux-sm86/strata` 与 `artifacts/shm-tools-linux/strata_bridge`，然后运行：
  ```powershell
  python -u serve-qwen-dual.py --config .local\tunnel-qwen38-win-linux.json --port 8080 --vision
  ```
- **实测对比（RTX 5070 Win + RTX 3060 Linux，5GbE，0 SSD 读盘，`DFlash2 w4·0.7`，`route_prior=1.5`）**：

  | 切分与配置 | 5070 显存占用 | 3060 显存占用 | TTFT | 中文 512 tok | Python 异步 512 tok | FastAPI 768 tok | Vision 实测 |
  | --- | --- | --- | --- | --- | --- | --- | --- |
  | `33/15` · `1344/2176E`（无 Vision） | `11,128 / 12,227 MiB`（余 `815 MiB`） | `10,715 / 12,288 MiB`（余 `1,216 MiB`） | `0.91–1.19 s` | `71.94 tok/s`（wall `63.22`） | `83.58 tok/s`（wall `72.72`） | `99.93 tok/s`（wall `86.56`） | 未开 |
  | **`31/17` · `1536/2304E`（Vision ON）** | **`11,571 / 12,227 MiB`**（余 `372 MiB`） | **`11,297 / 12,288 MiB`**（余 `634 MiB`） | **`0.79–0.81 s`** | `70.92 tok/s`（wall **`63.94`**） | **`83.82 tok/s`**（wall **`74.06`**） | `98.93 tok/s`（wall **`89.70`**） | **PASS（`3.15 s`）** |

- **为什么把从机 3060 从 Windows 换成 Linux 后，双机 Qwen3.8 峰值 decode 提速不明显？**
  - 实测日志显示关键路径瓶颈在 **Windows 5070 Head**（占总计算时间 `~58%`，VRAM 命中 `83%`），而 **3060 Tail** 即使在 Windows 下也能达到 `99.3%` VRAM 命中且 `~60%` 的时间都在等 5070（`SHM_PEER_WAIT`），且 Strata 的 CUDA Graph 已经抹平了 WDDM 发射延迟。
  - Linux 从机的真正红利在于：**多出 `~1.2 GiB` 显存余量**（支撑 `31/17` 切分，使 TTFT 从 `1.19 s` 降到 `0.80 s`、整轮 wall 速度提升至 `89.7 tok/s`）、**Vision 走 Head CPU 零显存开销**，以及从机可 24/7 无桌面稳定运行并随时切单机跑 Qwen4。

#### 3. 附录指南（从机 Linux 3060 装机、SSH 调试与单机 Qwen4 玩法）

> 注：单机 Qwen4 不属于 Strata Tunnel 双机协议，但复用同一台 Linux 3060 与局域网网桥思路，作为同仓附录收录，方便一站式复现：
- [附录 1：Linux 推理从机（RTX 3060）装机、双网卡 5GbE、SSH 调试与 `gpu-unlock` 指南](docs/guides/3060-linux-setup-and-ssh.md)
- [附录 2：RTX 3060 12 GB Linux 单机部署 Qwen4-35B-A3B（256K · DFlash2 · 130+ tok/s）与 SSH 远程运维指南](docs/guides/3060-standalone-qwen4.md)

---

### DeepSeek-V4.1-Flash 双机支持（Project Maya · Win+Linux & `:8081` 局域网网桥）

> **版本说明**
> - **`v0.6.0` 是最后一个支持 `Win + Win` 双机的版本**；自 **`v0.7.0`** 起全面转向 **`Win + Linux`** 与 **`Linux + Linux`**（新增 `patches/maya-engram-q3k.patch` 支持 `Q3_K` Engram、`--ram-skip-w` 开关与 Linux 副机全流程验证）。
> - **写给 AI 助手与排错者**：下方每一步均写明了「**在做什么 / 验收信号 / 失败排查**」，部署遇到卡点时可直接把本段和报错日志交给 AI 助手逐步修复。

`v0.6.0` 新增基于 [Project Maya](https://github.com/Niko1221/project-maya) 的 **DeepSeek-V4.1-Flash**（`UD-IQ1_M` / `UD-IQ2_XXS` + `DSpark-XS2`）配置化双机运维工具链，并内置面向局域网客户端的 **`:8081` 兼容监控与转发网桥（`maya_lan_bridge.py`）**。

#### 第 1 步：准备两台机器的底层前提（网络 + SSH 免密 + 引擎二进制）
- **在做什么**：
  1. **直连网口静态 IP**（如主节点 `10.77.0.1/30`、副节点 `10.77.0.2/30`，MTU 保持一致 `1500`，关闭网卡节能 EEE，避免掉速到百兆/千兆）；
  2. **SSH 免密登录**：主节点可用 `ssh -i <私钥> <user>@10.77.0.2 "echo OK"` 无需输密码直接返回 `OK`（重装系统后若报 `REMOTE HOST IDENTIFICATION HAS CHANGED`，用 `ssh-keygen -R 10.77.0.2` 清旧指纹）；
  3. **两端编译好对应显卡架构的 `maya-ds4`**：例如主节点 `sm_120`（RTX 5070）、副节点 `sm_86`（RTX 3060），CUDA 13+（Linux 上若默认 GCC 过新，CMake 传 `-DCMAKE_CUDA_HOST_COMPILER=/usr/bin/g++-13`）。
- **验收信号**：主节点免密 SSH 能调通副节点 `nvidia-smi` 且副节点能执行 `maya-ds4 --help`。

#### 第 2 步：生成 `.local\maya-dual.json`（解耦所有硬编码路径与 IP）
- **在做什么**：复制对应拓扑的配置模板到 `.local\maya-dual.json`（该目录已 gitignore，不污染仓库），把双机 IP、SSH 私钥、Python 路径、`maya-ds4` 路径、模型 Pack 目录集中填好。
```bat
mkdir .local 2>nul
rem Win + Win 双机（最后一个 Win+Win 版本默认模板）：
copy examples\maya-dual.example.json .local\maya-dual.json

rem Win + Linux 副机（实验版，配置中 peer.platform = "linux"）：
rem copy examples\maya-dual.linux-peer.example.json .local\maya-dual.json
```
- **常见排错**：Linux 副机必须设置 `"platform": "linux"` 且所有 `peer.*` 路径使用 POSIX 斜杠（如 `/home/user/maya-ds4/maya-ds4`）；Win 副机省略 `platform` 或设为 `"windows"`。

#### 第 3 步：双机全量体检（`maya-doctor.py`）
- **在做什么**：在不启动推理的前提下，一次性检查双端活跃网卡速率、直连 SSH RTT、双端 GPU 显存与 PCIe 链路、`lane-times.txt` 状态，以及双端 `--pack-info` 专家布局是否完全一致。
```bat
python maya-doctor.py
```
- **验收信号**：输出 `Summary: OK=10  WARN=0  FAIL=0` 且 `pack.parity` 显示 `Host and peer packs match.`。
- **常见排错**：
  - 若 `peer.pack` 报 `DEAD PACK` / `model_dir ... is not there`：说明副机 `maya-ds4/ds4.txt` 里的 `model_dir` 还是主机盘符（如 `D:\Models\...`），跑一次 `python maya-sync.py --pack-only` 会自动改写成副机实际路径；
  - 若 `peer.lane` 提示 `lane=off`：删掉副机 `maya-ds4/lane-times.txt` 让引擎下次启动重测 PCIe 带宽；
  - 若网卡掉到 `100 Mbps`：检查水晶头、关闭 EEE 与 Windows 网卡属性 `WolShutdownLinkSpeed`。

#### 第 4 步：5GbE 直连同步模型与元数据（`maya-sync.py`）
- **在做什么**：通过 SSH 在副机临时拉起一个监听 `10.77.0.2:55009` 的明文 TCP 接收端，绕过 Windows `scp` 单核加解密瓶颈跑满 5GbE（实测 `450–593 MB/s`）；同时自动剥离 `tensors.txt` 里的 `e_drive/` 前缀、按副机平台改写 `ds4.txt` 的 `model_dir` 并做 `--pack-info` 验收。
```bat
rem 传权重 + 元数据（副机已有 >100GB Engram 分片时加 --skip-engram 跳过）
python maya-sync.py --skip-engram

rem 仅同步 pack 元数据与修正 ds4.txt / tensors.txt
python maya-sync.py --pack-only
```
- **验收信号**：输出 `[SYNC DONE]` 且 `[PEER] pack-info: the pack can load`。

#### 第 5 步：一键启停双机推理集群与三档预设（`Start-Maya-Dual.cmd` / `Stop-Maya-Dual.cmd`）
- **在做什么**：`serve-maya-dual.py` 按顺序完成 4 件事：① 清理双端旧进程 → ② 通过 SSH 向副机写入 `remote_front_agent.py` 并生成本地 stdio 垫片 `maya_3060_front_shim.py` → ③ 在主节点启动后段 Part Server（`10.77.0.1:8092`，负责 `11..39` 层 + Head + DSpark）→ ④ 启动主节点 WebUI/API（`:8080`）并通过 SSH 拉起副机前段（`0..10` 层），同时拉起 `:8081` 局域网网桥。
```bat
rem 默认启动（fast 预设：A 11:29, --experts 5, disk_skip_w=0.25, 128K, effort=15, think=1024, loop_max=2）
Start-Maya-Dual.cmd
rem 切换预设（fast / balanced / full）或长上下文 8192 分块：
rem Start-Maya-Dual.cmd --preset balanced
rem Start-Maya-Dual.cmd --preset full --long-ctx

rem 可选：自动扫描不同切层（10/11/12）并拆解主/副/网络耗时占比
rem python maya-tune-cut.py --cuts 10,11,12 --preset fast

rem 一键停机并自动清理主副机双端残留进程（Win 用 taskkill / Linux 用 pkill）
Stop-Maya-Dual.cmd
```
- **验收信号**：终端打印 `[READY] WebUI`、`[READY] API`、`[READY] LAN 8081`；若超时或早退，直接把 `.local/maya-dual-part.log`、`.local/maya-dual-front.log`、`.local/maya-dual-server.log` 交给 AI 助手即可精准定位。

#### 第 6 步：局域网接入与 `:8081` 兼容网桥（`maya_lan_bridge.py`）
- **在做什么**：主服务 `:8080` 提供原生 WebUI 与 OpenAI/Anthropic API；`:8081` 网桥为局域网内其他机器（Agent、监控脚本等）提供统一格式的 `/capabilities`、`/metrics` 实时聚合和 `/v1` 透明代理，并默认只放行本机 `127.0.0.0/8` 与主机同网段 `/24` IP（加 `--no-lan-bridge` 可关闭）。
- **端点清单**：
  - **WebUI / 实时监控**：`http://<HOST_LAN_IP>:8080/` · `http://<HOST_LAN_IP>:8080/#monitor`
  - **主 OpenAI / Anthropic API**：`http://<HOST_LAN_IP>:8080/v1`（`/v1/chat/completions`、`/v1/messages`）
  - **`:8081` 局域网网桥**：`http://<HOST_LAN_IP>:8081/capabilities` · `http://<HOST_LAN_IP>:8081/metrics` · `http://<HOST_LAN_IP>:8081/v1`
- **附带组件**：
  - **单卡极速启动器（Basalt + Qwen4-35B-A3B）**：`Start-Basalt-Qwen4.cmd` / `Stop-Basalt-Qwen4.cmd`（同样复用 `:8081` 局域网网桥）。
  - **思考回溯熔断补丁**：`patches/maya-think-loop-breaker.patch`（`MAYA_DS4_THINK_LOOP_MAX` 与请求级 `thinking_budget` 覆盖）。

详细实测数据与架构拆解见 [README-MAYA-DUAL.md](README-MAYA-DUAL.md)。

### Edge0-145B 双机实验支持（v0.5.1 · CMD 启动 + 内置监控）

> **实测结论说明（实验性支持）**：`v0.5.1` 已打通 **Edge0-145B-q3k** 在双 Windows 主机（5GbE 直连）上的常驻双机推理链路、OpenAI 兼容 API（含 `reasoning_content` / `<tool_call>` / `/capabilities`）以及内置 `/status` 实时监控网页；在 RTX 5070 + RTX 3060（Cut 32/16、Q8 Dense、64K、q4_0 KV）上连续跑完 24 轮代理任务、上下文拉到 42K 时仍保持 `33–43 tok/s`、双卡热专家 `5,354 E`、SSD 专家读取 `0 B`。**但需要坦诚说明：该模型在 PRISM-9 第一轮实测中生成质量并不理想**——它是目前测过的所有大小模型里唯一一个第一轮输出没有任何光线反射/折射效果的模型，因此仅作为实验性支持提供，不建议作为主力代码模型替代 Qwen3.8-Flash-Next 或 Hy4 Flash。

```bat
copy examples\edge0.example.json .local\edge0.json
rem 编辑 .local\edge0.json 填入两端模型目录、CUDA 13 DLL 目录、引擎路径和从机 SSH 信息

rem 启动双机常驻 API（默认 :8081/v1）+ 内置实时监控界面（:8081/status）
start-edge0-dual.cmd --cut 32 --latent 8 --context 65536 --kv q4_0 --head-ple-io mmap
```

- **OpenAI API**：`http://127.0.0.1:8081/v1`（局域网 `http://<HOST_IP>:8081/v1`）
- **实时监控界面**：`http://127.0.0.1:8081/status`（展示两端 VRAM / RAM、GPU 温度、热专家数、实时 tok/s、TTFT、MTP 接受率与近期请求历史）
- **引擎构建**：`build-edge0-tunnel.cmd 120-real`（Head）/ `build-edge0-tunnel.cmd 86-real`（Tail）

For Qwen, start with `python tunnel-doctor.py` and the [deployment guide](docs/deployment.md)
for the two host roles, CUDA 13+ runtime checks, SSH/SFTP setup, required ports,
direct Ethernet, and API access from a third machine.

**Live demo video (ZH/EN audio & subtitles):** [RTX 5070 + RTX 3060 Dual-Host Live Test on YouTube](https://youtu.be/OzyuzYeT3lU) · [中文图文拆解与在线可玩演示](https://www.parisberries.com/zh-hans/articles/strata-tunnel-dual-host-2026-11-30/) · [English Write-up](https://www.parisberries.com/en/articles/strata-tunnel-dual-host-2026-11-30/) The [IQ3 24/24 preset](#build-and-run-the-dflash2-preset) below is a
separate single-request benchmark. Using the bridge with another inference
engine requires an adapter for its layer boundary, activation layout, and
state commit logic.

## Windows CMD 快速开始

这个入口运行 **双机常驻 OpenAI 兼容 API**（默认示例为 Qwen3.8-Flash-Next UD-Q4_K_XL v3.1，已将切层 `cut`、模型几何参数、上下文/KV 和两端专家配比从代码解耦到配置文件）。任意两张不同显存/内存的 **CUDA 13+** 显卡都可以通过 `tunnel-doctor.py` 自动计算推荐切层与专家数并生成配置模板；配置结构同时预留了 Linux 节点与 Basalt 容器格式字段。实测基线组合为 RTX 5070 12 GB + 64 GB RAM 与 RTX 3060 12 GB + 32 GB RAM（31/17 切层，128K 上下文，k8v4，32,768 显存 KV 窗口）。

### 一键体检与自动配参（`tunnel-doctor.py`）

填好 `.local\connection.json` 后，先跑一次体检脚本。它会自动检测两端 Python、SSH/SFTP、`bridge_port` 端到端 TCP 连通与 RTT、**CUDA 13+** 驱动和 cuBLAS DLL、两端实时空闲显存/内存以及模型资产，直接算出推荐的 `cut`、`head_experts`、`tail_experts`、`head_ram_gib`、`tail_ram_gib`，并输出多档预填充模式对照表和可直接使用的 `tunnel.json` 模板：

```bat
rem 对接真实两台机器并直接生成配置模板
python tunnel-doctor.py --connection .local\connection.json --head-model-root "D:\Models\Qwen-Q4-v31" --tail-model-root "C:\Models\Qwen-Q4-v31" --write-config .local\tunnel.json

rem 对现有配置复检（只读体检 + 端到端桥接端口探针）
python tunnel-doctor.py --config .local\tunnel.json

rem 离线估算任意双卡组合（例如 RTX 4090 24G/64G + RTX 3060 12G/32G）
python tunnel-doctor.py --simulate --quant q4_k_xl --head-vram-gib 22.5 --head-ram-gib 56 --tail-vram-gib 11.5 --tail-ram-gib 26 --show-template
```

首次部署先核对两端软硬件、SSH/SFTP、模型文件和内网端口。从第三台机器使用 OMP、Agent 或监控时，按部署指南单独开放主机端口。 [双机部署指南](docs/deployment.md)

### 构建和准备文件

在主机安装 Git、Python 3.11+、VS 2022 C++ Build Tools、CMake、Ninja、CUDA 13 和 Windows OpenSSH 客户端。从机需要 Python 3.11+、匹配的 CUDA runtime DLL、OpenSSH 服务和 SFTP。SSH 连接使用已验证的 ED25519 主机密钥和本机私钥。

```bat
git clone https://github.com/dongzn2017/Strata-Tunnel.git
cd Strata-Tunnel
git clone --branch v0.2.28 https://github.com/Niko1221/Strata.git upstream
git -C upstream checkout --detach e654c31512de7dce66cd767c210ffb28d8e26fb9
call build-shm-engine.cmd
call build-shm-engine.cmd sm86
python -m pip install -r upstream\terminal\requirements.txt
mkdir .local
copy examples\connection.example.json .local\connection.json
copy examples\tunnel.example.json .local\tunnel.json
```

如工具链找不到 CUDA，构建前在 CMD 里用 `set "CUDA_PATH=实际 CUDA 13+ Toolkit 目录"`。`build-shm-engine.cmd` 默认构建 SM120（RTX 5070/5090）到 `artifacts\shm-engine`，并支持按任意目标架构传参构建，例如 `build-shm-engine.cmd sm86`（RTX 3060/3090）、`build-shm-engine.cmd sm89`（RTX 4090/4080）、`build-shm-engine.cmd sm80`（A100），产物写入 `artifacts\shm-engine-sm<NN>`。`tunnel-doctor.py` 会根据两端 `nvidia-smi` 自动提示对应的构建命令。

每台机器准备同一模型版本的 GGUF 分片放到各自 `MODEL_ROOT\gguf`（若使用外置 Engram/PLE，另准备同版 PLE 文件）。运行下面的准备命令会校验文件 SHA-256、生成原生 pack，并写入引擎要求的本机回执。有同版的完整 pack 时直接复用。默认不加 `--generic` 时校验固定版 Qwen3.8-Flash-Next **UD-Q4_K_XL v31** 和 `Q8_0` Engram（`54,400,261,312` 字节）；其他量化（如 IQ4_XS、IQ3_XXS、Swift-1.5 等）加 `--generic` 即可自动扫描目录内所有 `.gguf` 分片。 [固定模型版本](https://huggingface.co/unsloth/Qwen3.8-Flash-Next-GGUF/tree/f5d175de2cf7f720d45d6064019a81fcf056e986) · [Q8_0 Engram](https://huggingface.co/unsloth/Qwen3.8-Flash-Next-GGUF/tree/f5d175de2cf7f720d45d6064019a81fcf056e986/engram)

在两台机器的 CMD 中分别执行，替换示例路径。从机生成 pack 时，同样需要上面固定版本的 `upstream` 和 Python 依赖；也可以先复制已准备好的同版 pack，再执行从机命令生成本机回执。

```bat
rem 主机（固定 Q4_K_XL v31 + Q8_0 Engram）
python prepare-tunnel-assets.py --role head --model-root "D:\Models\Qwen-Q4-v31" --ple-table "D:\Models\engram-Q8_0-v31.gguf"
rem 从机
python prepare-tunnel-assets.py --role tail --model-root "C:\Models\Qwen-Q4-v31" --ple-table "C:\Models\engram-Q8_0-v31.gguf"
rem 其他模型或量化（无须固定 Q4_K_XL 校验和，--ple-table 可省略）
python prepare-tunnel-assets.py --role head --generic --model-root "D:\Models\Qwen-IQ4_XS-v31"
```

编辑 `.local\connection.json` 填写从机 IP、SSH 账号、私钥路径和 `known_hosts` 路径。编辑 `.local\tunnel.json` 填好两端模型根目录、Q8_0 Engram 和 CUDA DLL 路径。JSON 里的 Windows 路径可以用 `/`。`head.profile` 使用固定 checkout 的 `upstream/terminal/data/expert-profile.bin`。SSH 账号需要能在从机的 `C:/Strata-Tunnel` 下写入 worker 文件和日志。`bridge_port` 是从机层间通信端口，默认 `55009`，防火墙只需允许主机地址访问。独占直连网线时，可选填 `bridge_ip` 指向从机的直连网口；SSH 仍使用 `connection.json` 里的地址。

两端的 `runtime_dir` 分别指向本机存放 `cublas64_13.dll` 和 `cublasLt64_13.dll` 的目录。CUDA Toolkit 13.0.1 的目录通常是 `bin\x64`。

启用 DFlash2 时，在主机配置 `draft_model` 和 `draft_vocab`，分别指向匹配 Flash-Next 的 DFlash2 Q4_0 selector pack 和 `draft_vocab.bin`。只跑文本可以省略 `vision`。需要图文请求时，按 [视觉 API](#dual-host-vision-api) 配置 `vision.exe`、`vision.mmproj` 和 `vision.model`，图像编码在主机的 CPU 上执行。

### CMD 启动和参数

先在主机启动纯文本档。API 在 `127.0.0.1:8080/v1`。主机会经 SSH 部署并拉起从机 worker。出现 `Dual API ready` 后，在另一个 CMD 窗口运行 `curl`。在服务窗口按 Ctrl+C 可结束服务。

```bat
run-tunnel.cmd --help
run-tunnel.cmd --config .local\tunnel.json --port 8080 --prefill-batch 2048 --no-vision --drafting off
```

```bat
curl http://127.0.0.1:8080/v1/models
```

配置好资产后，启动时加 `--vision` 开启图文输入，或用 `--drafting dflash2` 开启文本草稿验证。

| 参数 | 意义和调法 |
| --- | --- |
| `--config FILE` | 双机配置文件（兼容旧版 v1 与解耦后的 v2 模板）。CMD 入口从仓库目录解析相对路径。 |
| `--port N` | 主机的本地 HTTP API 端口，默认 `8080`。层间 TCP 端口由 `bridge_port` 单独设置。 |
| `--cut N` | 分配给从机的起始层号（覆盖 JSON 中的 `cut`，范围 `2 .. layers-1`），任意双卡可按显存/内存自由切层。 |
| `--context N` | 上下文长度（默认 `131072`），配合 `--kv-format`、`--kv-resident` 调节显存 KV 窗口。 |
| `--model-id STR` | 暴露在 `/v1/models` 中的模型 ID（未指定时按模型与 PLE 自动推导，旧版 Q4_K_XL v31 保持原 ID 兼容）。 |
| `--prefill-batch N` | 图文请求的预填充块大小。`0` 用串行路径，`2–2048` 用分块。块越大，临时显存和单次桥接帧越大。 |
| `--vision`、`--no-vision` | 显式开启或关闭 API 的图片输入。开启需要配置 `vision` 资产。省略开关时沿用配置文件。 |
| `--drafting off\|dflash2` | 解码是否启用草稿。`dflash2` 由主机起草、两端验证（已支持历史带图对话的纯文本解码段，并在批量预填充末尾喂入 128 token prompt tap）。 |
| `--spec-width N` | DFlash2 验证窗口宽度（`2–8`，推荐 `4`），配合 `--no-spec-split` 关闭拆分窗口开销。 |
| `--draft-conf N` | DFlash2 提议候选的最低置信度，默认 `0.7`，范围 `0–1`。提高它会减少低置信度提议。 |
| `--pool-workers N` | 两端 CPU 专家线程池工作线程数（推荐 `物理核数 - 1`，如 6 核设 `5`；也可按 `head_pool_workers` / `tail_pool_workers` 分设）。 |
| `--adapt-every N`、`--adapt-swaps N` | 每台机器本段内的 RAM↔VRAM 动态专家换入周期与单轮最大换入数（推荐 `4` / `32`，隐藏在对端等待窗口内）。 |
| `--pcie-frac F` | 本端 RAM 专家 miss 通过 PCIe DMA 交给 GPU 分担的比例（推荐主机 `0.25`、从机 `0.20`，配合 `partial_pin_gib` 启用 WDDM 部分锁页）。 |
| `--l2-prefetch` | 开启 Strata L2 预取与 DFlash2 PDL（`STRATA_L2_PF=1` + `STRATA_DF_PDL=1`）。 |
| `--route-prior F` | 可选有损极速开关：`STRATA_ROUTE_PRIOR` 显存常驻专家路由偏置（默认 `0` 无损；设 `1.5` 轻度偏置、5070+3060 5GbE 实测 69–84 tok/s）。 |
| `--route-tail-skip N` | 可选有损尾部专家跳过：`STRATA_ROUTE_TAIL_SKIP`（默认 `0` 关闭；如设 `7` 配合 `--route-prior 2.0` 可达 73–84+ tok/s，设 `5` 配合 `3.0` 峰值 96.6 tok/s）。 |
| `--head-experts N`、`--tail-experts N` | 两端固定放到显存的专家数（上限已放开至本段全部专家，适配 24 GB / 32 GB 大显存卡）。 |
| `--head-ram-gib N`、`--tail-ram-gib N` | 两端用于专家权重的 RAM 预算，单位 GiB。引擎根据实际可用 RAM 设上限，启动时检查本端所有专家都已驻留。 |

老版 5070 + 3060 配置文件不填 `cut` 与 `model` 时自动沿用 `31/17` 与 `2048 + DFlash2` 实测默认值（主机 **1,280 显存专家 / 44 GiB RAM**，从机 **2,112 显存专家 / 22 GiB RAM**；`512` 及以下无草稿为 `1,880 / 2,150`）。其他显卡组合或模型直接用 `tunnel-doctor.py` 计算并写入 `cut`、`head_experts`、`tail_experts`、`head_ram_gib`、`tail_ram_gib`。CLI 参数优先于 JSON，同名 JSON 键用下划线。

1. **先测冷首字**。同一条输入分别跑 `--prefill-batch 512 --drafting off` 和 `--prefill-batch 2048 --drafting off`，对齐专家配置和实际新输入 token 数。2048 初始化报告显存不足时，优先减对应一端的显存专家数，或先用 `1024`。
2. **检查全驻留**。`Resident expert layout failed` 表示某端仍有专家放不下，或显存专家数未达到设定。用监控同时看显存和 RAM。显存有余、RAM 紧张时适当增加那一端的显存专家；显存紧张时减少显存专家并核对 RAM 余量。跑完请求确认 `Expert file reads` 为 `0 B`。
3. **再测续算和 DFlash2**。请求重复或追加后，看 `Cached prefix` 和首字。相同 token 的前缀可在两端继续算，切换到不匹配的会话会从头预填充。单独切换 `--drafting` 比较 `Decode`、`Drafts accepted` 和生成结果，在同一输入和输出预算下对照。

### 独立监控

主机用相同的 SSH 配置采集从机状态。监控监听 `8765`，与 HTTP API 端口和层间 TCP 端口各自独立。

```bat
python monitor.py --name "RTX 5070" --bind 127.0.0.1 --port 8765 --ssh-connection .local\connection.json
curl http://127.0.0.1:8765/api/cluster
```

浏览器打开 `http://127.0.0.1:8765/`，可以看两端显存、RAM、Prefill、Cached prefix、First token、Decode、Drafts accepted 和 Expert file reads。另一台管理机访问时，将 `--bind` 改为主机的管理网 IP，并用 `--allow-client` 指定管理机 IP。纯直连场景也可以在两端各起监视器，再用 `--peer` 聚合。 [双端监控示例](#monitor-both-hosts)

## Build and run the DFlash2 preset

Build with Windows x64, Visual Studio 2022 C++ Build Tools, CUDA 13, Git,
CMake, and Ninja. The stage script uses Python 3.11 or newer. Both hosts
need the CUDA runtime DLLs, the same model revision and pack receipt, and the
same expert profile. The profile in `upstream/terminal/data/expert-profile.bin`
matches the tested profile. Put the DFlash2 selector pack and its draft
vocabulary on the 5070.

```powershell
git clone --branch v0.2.28 https://github.com/Niko1221/Strata.git upstream
git -C upstream checkout --detach e654c31512de7dce66cd767c210ffb28d8e26fb9
.\build-shm-engine.cmd
.\build-shm-engine.cmd sm86
```

Set `CUDA_PATH` to the toolkit directory before building if it is installed
outside the normal CUDA search path. Copy the corresponding engine and
`strata_bridge.exe` to each host. The launcher expects the model pack at
`MODEL_ROOT/pack`, GGUF shards at `MODEL_ROOT/gguf`, and
`MODEL_ROOT/pack-receipt.json`. See the
[bundled numeric parity reference](references/iq3-xxs-v31-greedy.json) for the
model revision, generation input, and expected output.

Use the same run ID, TCP port, and tail IP on both hosts. Start the
3060 command first, then start the 5070 command after `BRIDGE_LISTENING`.
Set the executable and data paths in the following arguments separately on
each host.

```powershell
$common = @('--preset', 'iq3-dflash2', '--run-id', $runId, '--ip', $tailIp, '--port', '49324',
            '--engine', $engineExe, '--bridge', $bridgeExe, '--model-root', $modelRoot,
            '--runtime-dir', $cudaDllDirectory, '--profile', $expertProfile)
# On the 3060
python .\run-qwen-tcp-stage.py tail @common
# On the 5070
python .\run-qwen-tcp-stage.py head @common --draft-model $draftPack --draft-vocab $draftVocab
```

Generate `$runId` once with `[guid]::NewGuid().ToString('N')`. Copy that
value to both hosts. Add `--spec-width 1` on both sides and omit the draft
files for the serial control. The preset uses a two-position verification
window with separate groups, checks the output IDs, and requires all target
experts to be resident in VRAM or RAM during inference.

For other Flash-Next placements, pass the same `--cut` to both workers and
set each host's `--resident-gib` separately. A different quantization needs
its own model receipt and matching `--reference`. The bundled IQ3 reference
covers the tested IQ3 weights.

The UD-Q4_K_XL-v31 snapshot `f5d175de2cf7f720d45d6064019a81fcf056e986`
passed a full-model 32/16 test at 1,024 context cells and k8v4, with drafting
disabled. Both hosts used `--expert-slots 1700`, with RAM budgets of 44 GiB
on the head and 22 GiB on the tail. The 32 output IDs matched the unsplit
5070 reference. Decode measured 23.55 tok/s across the two hosts and
7.41 tok/s on the single 5070. Both workers reported zero expert file reads
during the request. The test used the existing file-backed PLE configuration.
[TCP report](artifacts/qwen-tcp-relay/19b242f86d2744d6ac83210b24686a34/relay.json).

### Direct Ethernet

For a dedicated cable, assign the 5070 `10.77.0.1/30` and the 3060
`10.77.0.2/30`. Leave the gateway empty on the dedicated interfaces.
Allow the selected inbound TCP port on the 3060 from `10.77.0.1`, and set
`$tailIp = '10.77.0.2'` for both commands. The bridge uses one direct IPv4
TCP connection with the same process layout at 1 or 2.5 Gbps. Start each
stage locally to run without SSH or a remote job dispatcher.

### Monitor both hosts

The read-only monitor shows GPU load, VRAM, system RAM, stage layers, request
state, head throughput, and the completed expert file-read counters. It
listens separately from the inference bridge. Start it on the tail and
point the head's dashboard at the tail monitor.

```powershell
# On the 3060, using the actual addresses of the two hosts
python .\monitor.py --name 3060 --bind $tailIp --allow-client $headIp

# On the 5070
python .\monitor.py --name 5070 --peer "3060=http://$($tailIp):8765"
```

Open `http://127.0.0.1:8765` on the 5070. The monitor reads the latest
head and tail stage states for the current Windows account. Pass
`--monitor-state-dir` to the stage launcher and `--state-dir` to the monitor
if they need to share another directory.

To view the same dashboard from a management PC, start the head monitor with
`--bind $headIp --allow-client $viewerIp` as well, then open
`http://HEAD_IP:8765` on that PC. For JSON use `GET /api/cluster` or
`GET /api/node`. On either LAN listener allow inbound TCP 8765 from the
configured client address if the firewall requires it. Use the monitor on
the private management network.

A separate management host can run its own dashboard with
`--viewer-only --peer "5070=http://HEAD_IP:8765" --peer "3060=http://TAIL_IP:8765"`.
In that mode allow the management host's address on both node monitors.

For a resident pair, the head can also collect tail telemetry over the same
SSH connection used to start it. Open `http://HEAD_IP:8765/` from the client
and use `/api/cluster` for the JSON snapshot.

```powershell
python .\monitor.py --name 'RTX 5070' --bind $headIp --allow-client $viewerIp --ssh-connection .\.local\connection.json
```

### Longer requests

Use `--workload FILE --spec-width 1` on both hosts to measure a real prompt
whose exact output is unknown. The JSON uses the same model revision,
engine arguments, environment, prompt IDs, and requested token count as a
reference. Supply `eos_ids` and, if the rendered prompt starts inside a
thinking block, `reasoning_budget_tokens` and `reasoning_close_token`. The
head enforces that budget and reports the actual generated and thinking token
counts. The token limit includes thinking. `--request-timeout` sets the
wall-clock limit in seconds. Prompt ingestion in this path is still one
position per round trip.

With UD-Q4_K_XL-v31 at a 31/17 cut, a 131,072-cell k8v4 context with a
32,768-cell VRAM window loaded all target experts into VRAM and RAM.
An 8,192-token chat prompt using medium effort and a 3,072-token thinking
budget reached the first token in 301.75 seconds. It generated 14,844
tokens, including 437 thinking tokens, and stopped at EOS before the
16,384-token cap. Decode averaged 29.21 tok/s, and both workers reported
zero expert file reads during the request.
[Long-request report](artifacts/qwen-tcp-relay/bccf7235eafc4efa825b9c47b335f21b/relay.json).

Pass `--ple-table PATH` to each stage to use a standalone Engram from the same
model revision. Both hosts must use the same table variant. The launcher still
uses the original model receipt and source shards for the other weights.

`run-qwen-dual.py` is the launcher for the 5070/3060 installation with Q4_K_XL
v31 and the verified Q8_0 Engram. It submits the tail through the registered
3060 queue and starts the head after the tail confirms expert residency. The
launcher pins the expert ranking and writes an independent ranked profile for
each stage. The 5070 holds 1,880 GPU experts from layers 0–30, and the 3060
holds 2,150 GPU experts from layers 31–47. Each stage requires all of its
remaining experts in RAM and checks the layout before generation. The LocalLlama
launcher reads the local installation settings from
`runtime/strata-launcher/tunnel.json`. Each launch runs one text request. Use
`--prompt-file` for multiline input or `--smoke` for the short startup check.

### Dual-host vision API

The API loads both Qwen stages at startup and reuses the same processes for
successive requests. It uses the Q4_K_XL v31 model revision above, a verified
Q8_0 Engram, 131,072 context cells, the fixed 31/17 split, and greedy
generation. Text and image requests can resume the last conversation at its
live position or at a saved prompt boundary. The new prefix must match the
token IDs and the positions, dimensions and SHA-256 fingerprints of its image
embeddings. A request without a matching boundary starts cold. The v31 BF16
projector encodes images on the head host's CPU. The tail receives the position
grid and boundary activations.

1. Build both engines using the commands above and install the Python
   dependencies with `python -m pip install -r upstream/terminal/requirements.txt`
   on the head. The tail needs Python on its SSH account's PATH, CUDA runtime
   DLLs, and a Windows OpenSSH server with SFTP and a trusted ED25519 host key.
   Allow the layer bridge port on the tail from the head's address.
2. Prepare the matching model pack, shards and receipt on both hosts. Use
   `prepare-tunnel-assets.py` as shown in the [CMD quickstart](#windows-cmd-快速开始).
   Put the Q8_0 Engram on each host.
   The Engram is 54,400,261,312 bytes. Its expected SHA-256 is
   `e3d76a2747c1fe53e3420d1bb7fd9593aafd03035fee4926317db80ad5c5296a`.
   After verifying the size and hash on each host, write a `<table>.verified.json`
   containing `bytes`, `sha256` in lowercase, and the verified file's modification
   time. Use `mtime_ns` from Python's `Path.stat().st_mtime_ns` on the head and
   `mtime_ticks` from PowerShell's `LastWriteTimeUtc.Ticks` on the tail.
3. Copy [the tunnel config](examples/tunnel.example.json) and
   [the SSH config](examples/connection.example.json) into `.local/` as
   `tunnel.json` and `connection.json`. Replace the example addresses and paths.
   The head deploys the tail engine, bridge and profile over SSH. Keep the
   tail's model files in place before starting the API.

For image input, add a `vision` object to the head's configuration. The
`model` field points to the matching Qwen tokenizer GGUF, for example the
first shard. Use a compatible released `strata-vision.exe` and the v31
BF16 projector with SHA-256
`2e788f8c511d8093c7b43cb87b2fd7e14228340318057f8fb20c86df2efe2355`.

```json
"vision": {
  "exe": "C:/Strata/strata-vision.exe",
  "mmproj": "D:/Models/Vision/mmproj-BF16.gguf",
  "model": "D:/Models/Qwen-Q4-v31/gguf/Qwen3.8-Flash-Next-UD-Q4_K_XL-00001-of-00004.gguf",
  "max_tokens": 300,
  "threads": 4
}
```

```powershell
.\run-tunnel.cmd --config .\.local\tunnel.json --prefill-batch 2048 --vision
```

After `Dual API ready`, run `Invoke-RestMethod http://127.0.0.1:8080/v1/models`
in another terminal.

The API listens on loopback and provides OpenAI-compatible chat completions,
including SSE, tool calls, and `image_url` data URLs. The model ID is
`qwen3.8-flash-next-q4-k-xl-v31-q8-0-dual-vision`. A LAN client such as OMP
can connect through a LAN relay on the head and use the separate monitor port.
See the [LAN setup](docs/deployment.md#lan-client-access) for the forwarding
and client settings. The example config starts with vision disabled. Omit the
flag to follow the config, or use `--no-vision` to override it.

For pipelined text and image prefill, set `prefill_batch` to 2–2048 in the
local config, or use `--prefill-batch` for the current launch. Blocks above 512
use a default expert allocation that leaves more GPU memory for prefill.
Omit the key or set it to `0` for serial prefill. During batched prefill, the
head can compute the next block while the tail consumes the current one.

Set `drafting` to `dflash2` in the local config with the head's `draft_model`
and `draft_vocab` paths to enable two-position verification for text decode.
The head loads the drafter and both stages verify the target rows before
commit. The drafter uses target features from the decode windows. Image
requests use the serial target decode path. Use `--drafting off` for a control run.

In one synthetic 36K-token test with 2,048-row blocks, adding a red image
after a long text request reused 34,816 tokens. Repeating the same image
reused 36,080 tokens, while replacing it with a same-size blue image reused
the text prefix and recomputed the image. The response identified the new
color. Both stages reported zero expert file reads in this test.

One 8,192-input, 32-output text benchmark on the fixed Q4_K_XL pair measured
347.5 seconds to the first token in serial mode, 98.3 at 64 rows, 38.2 at
256, and 24.5 at 512. The 256 run matched all 32 serial token IDs in this
sample. The 512 run matched 29 positions. Both stages recorded zero expert
file reads during each request.

At 512 rows, separate synthetic retrieval prompts of 33,792 and 109,231
tokens reached the first token in 97.0 and 319.4 seconds. Each recovered all
three requested values from different parts of its input. Both requests ran
beyond the 32,768-cell GPU KV window and recorded zero expert file reads.
These timings exclude process startup and model loading.

### Repository contents

The repository includes the bridge and worker sources, build scripts, upstream
patches, CMD entry point, sample configs, monitor and dashboard, parity reference,
and project logo. Fetch the pinned upstream source and model assets during
setup. Machine-local configs, credentials, model weights, and raw logs stay
local. The experiment history below references logs from the local `artifacts/`
folder.

## License

Strata-Tunnel is licensed under the [MIT License](LICENSE). The patched Strata
code carries its [upstream MIT notice](licenses/Strata-MIT.txt). Obtain model
weights and runtime dependencies under their respective upstream terms.

## Historical baselines

For the exact single-GPU setup, process roles, parameters and timing method, see
the [RTX 5070 test protocol in Chinese](SINGLE-GPU-TEST.zh-CN.md).

Open PowerShell in `D:\Strata-Tunnel`. VS Code tasks in this folder use the
same working directory. None of these tests starts an HTTP or TCP listener.

```powershell
.\run-inkling-baseline.ps1
.\run-shm-benchmark.ps1
.\run-qwen-split-parity.ps1
```

- **Model:** Strata v0.2.22, CUDA 13 Inkling engine 0.1.69. The first script
  verifies a 419 MB engine archive and a 7.76 GB Inkling-2-Mini UD-IQ1_S GGUF
  by SHA-256. It uses fixed input IDs, one GPU, one slot, greedy sampling and
  no drafting. Two independent engine runs must return the same token IDs.
  Results: [artifacts/inkling-baseline.json](artifacts/inkling-baseline.json).
- **Transport:** Requires CMake, a Windows C++17 compiler and Windows SDK.
  Two mock workers and a local forwarding process exchange random data through
  four named single-producer/single-consumer mappings. QPC measures from the
  first worker's send to receipt of its echo; payload generation and comparison
  are outside the timing. Per size: 256 warmups, then 10,000 measured and
  byte-checked round trips. Results: [artifacts/shm-baseline.json](artifacts/shm-baseline.json).

## Flash-Next same-card check

The third script uses the local IQ3_XXS v3.1 resident preset only to locate
the engine and weights and reuse its runtime settings. It does not edit the
preset. It runs CUDA engine 0.1.69 twice in sequence on GPU 0, with a 32 GiB
host expert budget (at least 40 GiB free RAM required). The second run adds
only `--layer-split 24 --split-device 0`. Both get the same raw token IDs via
stdin, with `temperature=0`. The native IQ pack requires `--spec 2` or larger;
neither run loads a drafter, and suffix and lookup proposals are disabled.

On 2026-11-27 on the RTX 5070, 14 input tokens produced **32/32 identical
output token IDs**. Each `DONE` reported zero proposed or accepted drafts. The
split engine confirmed layers 0-23 and 24-47 both ran on CUDA0. The
[parity report](artifacts/qwen-iq3-parity/20261127-061619-274/parity.json)
contains the exact inputs, both outputs and settings. Each rerun writes a new
timestamped directory with stdout and stderr from each arm.

This is a short-prompt decode check, not a speed measurement or two separate
workers. The split run reported `prefill_stages=1` and `chunk=0`; it did not
exercise a multi-stage batched prefill. See [the upstream split guide](https://github.com/Niko1221/Strata/blob/v0.2.22/docs/MULTI_GPU.md).

## Two real workers on local SHM

In `D:\Strata-Tunnel`, with the pinned `upstream` checkout and the IQ3
same-card reference above:

```powershell
.\build-shm-engine.cmd
.\run-qwen-shm-relay.ps1
```

The build needs MSVC x64, CMake/Ninja and CUDA with SM120 support. It uses
`CUDA_PATH` or the local portable CUDA 13.0.1 toolkit, applies the
[v0.2.23 worker patch](patches/strata-v0.2.23-worker.patch) to the pinned local
checkout, and writes the engine and bridge under `artifacts`. Subsequent runs
only need the PowerShell command.

The launcher opens a per-run `Local\StrataTunnel-v1-<id>` namespace with four
TX/RX mappings, starts two independent `strata.exe` processes on GPU 0, and
sends one fixed-length greedy request to the head. The bridge copies frames;
it never evaluates layers. For each prompt or decode position, the head runs
layers 0-23; the tail runs 24-47, selects the next token, and returns its ID.
Both commit their local session state. The launcher checks both PIDs, the
distinct layers observed in each expert callback, the frame counts and the
output IDs against the unsplit reference. All three processes exit after the
request. Each run keeps its own stdout, stderr and report.

**Measured on 2026-11-27:** RTX 5070 12 GB, 14 prompt IDs, 32 generated IDs,
**32/32 matched**. Head PID 4560 and tail PID 15036 each observed exactly 24
layers, with 45 consecutive positions each. Bridge PID 24564 forwarded
2,304,720 activation bytes (45 x 51,216), plus one 4-byte token per position
in the reverse direction, excluding headers. See the [relay report](artifacts/qwen-shm-relay/20261127-070108-024/relay.json).

This is a serial, one-row relay, not a persistent chat service. The default
launcher keeps the original settings for comparison: global expert ranking,
full projections and full session allocation. Each worker has a 10 GiB host
expert budget; the launcher requires 28 GiB free RAM. Both still open the same
GGUF pack even when residency is limited to owned layers. No downloads,
batched worker prefill, speculative decoding or network traffic are involved.

## Optimized 5070 relay

```powershell
.\run-qwen-shm-relay.ps1 -CacheScope stage -MemoryScope stage -ExpertCacheSlots 640
```

`-CacheScope stage` restricts the existing expert ranking to the owned layers
before both VRAM fill and budgeted host residency. It does not change MoE
routing. `-MemoryScope stage` loads the range's block projections and carves
only its QSA/GDN session state; shared tensors and fixed scratch still cost
memory. The GPU slot option is a byte budget in largest-blob equivalents,
not a promise that every expert has the same size. These are opt-in settings.

Two **separate controlled experiments**, RTX 5070 only, 24/24 split, 10 GiB
expert RAM and two CPU pool workers per process, 1024 context. Each row is
the median of three fresh runs with alternating or rotated order, 14 input
IDs and 32 greedy outputs. Decode excludes load and TTFT (31 output intervals).
File MB/token is the sum of both engines' expert file-read byte counters over
those intervals, not a drive-wide I/O measurement. All outputs matched.

| Experiment and treatment | tok/s | TTFT (s) | File MB/token | Both ready, added VRAM (MiB) |
| --- | ---: | ---: | ---: | ---: |
| Cache: global rank, 128 | 4.83 | 3.18 | 708.7 | not sampled |
| Cache: stage rank, 128 | 7.40 | 1.76 | 368.7 | not sampled |
| Memory: stage rank, full allocations, 128 | 7.46 | 1.81 | 368.7 | 10,277 |
| Memory: stage rank, trimmed allocations, 128 | 7.42 | 1.80 | 368.7 | 6,574 |
| Memory: stage rank, trimmed allocations, 640 | 9.15 | 1.54 | 256.9 | 9,169 |

In the [cache A/B](artifacts/qwen-cache-ab/20261127-081902-393/speed.json),
the combined outside-layer counts fell from 164 GPU and 5,258 host-resident
expert entries to zero. In the [allocation A/B](artifacts/qwen-memory-ab/20261127-083517-036/speed.json),
each worker held 6 QSA and 18 GDN layers instead of 12 and 36. The two workers'
canonical arenas, allocated projections and session buffers together fell by
3,707 MiB. The driver snapshot difference was 3,703 MiB; with 640 slots the
workers still used 1,108 MiB less than the full-allocation control. The file
counts and token checks run in both arms; the unused batched prefill path is
skipped in all workers in the allocation experiment.

In the separate [310-input token check](artifacts/qwen-shm-relay/20261127-085941-145/relay.json),
the optimized relay matched all 32 outputs of the [unsplit release engine](artifacts/qwen-iq3-long-parity/20261127-082315-262/parity.json)
across 341 handoffs; TTFT was 43.87 s and decode 6.31 tok/s in this single
run. Worker prompt processing is still one position at a time. These are not
two-host or long-context throughput claims.

```powershell
.\measure-qwen-speed.ps1 -CompareCacheScopes
.\measure-qwen-speed.ps1 -CompareMemoryScopes
$reference = .\run-qwen-split-parity.ps1 -LongPrompt -PassThru
.\run-qwen-shm-relay.ps1 -ReferencePath $reference -CacheScope stage -MemoryScope stage -ExpertCacheSlots 640
```

## TCP layer bridge

Build the bridge and verify both real Qwen workers over TCP on the 5070:

```powershell
.\build-shm-engine.cmd bridge-check
.\run-qwen-shm-relay.ps1 -Transport tcp-loopback -CacheScope stage -MemoryScope stage -ExpertCacheSlots 640
```

The head bridge forwards its worker's 51,216-byte activation to the tail
bridge. The tail bridge returns the tail worker's token ID. Both endpoints
check the run ID, layer boundary, position, reply type and finish handshake.
Each worker still opens only its local shared memory. Tail and head must
each run their bridge and worker in the same Windows session.

For a 5070/3060 run, `build-shm-engine.cmd sm86` builds the Ampere worker
into `artifacts/shm-engine-sm86`. Use the usual `artifacts/shm-engine`
build on the 5070. Put the same IQ3_XXS model pack, four GGUF shards and
`pack-receipt.json` on each host. Use the same expert profile and the same
unsplit parity report. The stage launcher checks the model revision and
shard sizes against that report and receipt.

Start `run-qwen-tcp-stage.py tail` on the 3060, then
`run-qwen-tcp-stage.py head` on the 5070 with the same 32-digit hex
`--run-id`. Both take `--engine`, `--bridge`, `--model-root`,
`--runtime-dir` (the CUDA DLL directory), `--profile` and `--reference`.
Set `--ip` to the tail's specific LAN IPv4 address on both ends for direct
TCP, and use the tail's printed `BRIDGE_LISTENING` port for the head's
`--port`. The default IPv4 is loopback, which can be connected using an
SSH forward. The head sends the fixed greedy request and compares token IDs
with the unsplit reference. The two stage reports record each host's GPU,
layer bounds, frame counts and byte counts.

To measure just the transport, run `strata_bridge_probe.exe tail RUN_ID`
beside a tail bridge and `strata_bridge_probe.exe head RUN_ID ROUNDS`
beside the matching head bridge. The probe checks a checksum for each
activation and prints mean, P50, P95 and P99 worker-to-worker RTT in µs.

On 2026-11-29, the direct 1 Gbps LAN run split layers 0–23 onto the 5070
and 24–47 onto the 3060. Both ends recorded 45 handoffs and 2,304,720
activation bytes. The 32 greedy outputs matched the unsplit single-GPU
reference, with 3.13 s TTFT and 7.07 tok/s in this one short run.
The separate 128-sample transport probe measured 0.629 ms P50 and
0.662 ms P95. [Generation report](artifacts/qwen-tcp-relay/e359c49062f74ee3956ebf7ed3c9fc02/relay.json)
· [Transport report](artifacts/tcp-bridge-probe/284378d7b19d43aab3852e3ce6339793/probe.json).

For full expert residency, pass `--expert-slots 2400 --resident-gib 25
--require-resident-experts` to both stages. The launcher checks the sum of
GPU and RAM expert slots against the worker's layer range and checks every
position for expert file reads. PLE keeps its file-backed configuration.
On the same 14-token input and 32-token output test, both stages read zero
expert bytes from their files and matched all 32 output IDs. The 5070 held
5.95 GiB of experts in VRAM and 16.54 GiB in RAM. The 3060 held 5.95 GiB in
VRAM and 18.40 GiB in RAM. TTFT was 6.85 s and decode was 17.85 tok/s.
[Full-residency report](artifacts/qwen-tcp-relay/8187665b9d2e4239b8d26af5a4519470/relay.json).

### Speculative decode over TCP

Use bridges and engines from the same build on both hosts. For the
Qwen3.8 Flash-Next DFlash2 Q4_0 selector pack, add
`--drafter dflash2 --spec-width 2 --draft-taps 5,15,25,35,45 --draft-conf 0.7`
to both stages and `--draft-model PACK --draft-vocab FILE` on the 5070.
For MTP, use `--drafter mtp --spec-width 2 --draft-conf 0.7` on both stages
and `--mtp-runtime DIR` on the 5070. Omit these options for the one-token
control.

The launcher enables `--spec-split` at width 2, which verifies the two
positions as separate groups. DFlash2 and MTP both matched all 128 output
IDs from the serial target on a 308-token code prompt, with zero expert
file reads on either host. The joint two-row verifier diverged at token 97
with either drafter. In one run per mode, decode measured
[18.21 tok/s without drafting](artifacts/qwen-tcp-relay/c4e21a3936834c55b1b308cc58ba5488/relay.json),
[21.78 tok/s with DFlash2](artifacts/qwen-tcp-relay/9e328b6c262846e6b390178bcd85ac26/relay.json), and
[22.10 tok/s with MTP](artifacts/qwen-tcp-relay/002a44e0db6240e0b68730d4c12b9d81/relay.json).

The 5070 runs the drafter and the first 24 target layers. It sends a window
of activations and token IDs to the 3060, which runs the final 24 target
layers and verifies the candidates against the target's greedy picks.
The two hosts commit the same prefix to their own layers' state. The 3060
returns the accepted rows' three DFlash2 taps or the MTP final residuals so
the 5070 can draft the next window. The reports include offered and accepted
draft counts, payload bytes in each direction, expert file reads, and free
VRAM at startup. Prompt ingestion still sends one position per request.

## Cold expert pool over LAN

The [expert worker](run-lan-expert-worker.py) uses the existing native CUDA
evaluator from the earlier SSH experiment. It loads the selected raw GGUF
expert slices from the 3060's local model into one CUDA allocation before
serving activations. With a LAN ownership manifest, the patched 5070 engine
excludes those experts from its RAM copy, checks that each expert has one
owner, and sends the selected entries in each routed layer to the 3060.
Results return to their original routing slots for combination on the 5070.

The v0.2.22 short serial test assigned the 5,246 lowest-ranked IQ3_XXS
experts to the 3060 (9.999 GiB). The 5070 retained 2,583 GPU slots and
reduced its pinned expert RAM from 41.88 to 31.88 GiB. Expert file reads
were zero in both treatments and PLE remained file-backed. For the
one-token input and 32 output IDs, the fully resident 5070 ran at 18.90
tok/s and the LAN pool at 5.20 tok/s. The generated IDs first differed
at position 2. [Cold-pool report](artifacts/qwen-lan-cold-experts/021709fc12774eb7b4547f2b87a8e2ab/verified.json).

## Qwen 0.1.70 primary-only check

This separate experiment uses the **installed** Windows CUDA 13 Qwen 0.1.70
from release v0.2.23 and the verified shared E: Engram. The local v0.2.22
layer-worker checkout, production preset and remote machine are not changed.
Only GPU 0 is visible. There is no HTTP listener or second GPU involved.

```powershell
.\run-qwen-split-parity.ps1 -PrimaryBaseline -PrimaryContext 8192
.\measure-qwen-speed.ps1 -ComparePrimaryKv
.\measure-qwen-speed.ps1 -ComparePrimaryKv -BeyondKvWindow
```

The 32K-context tests compare `--kv k8v4 --kv-resident 0` (all attention KV
in primary VRAM) with `--kv-resident 20480` (a GPU window and primary-host
pinned RAM). Both use the same local IQ3_XXS v3.1 model, private copy of the
expert profile, 32 GiB host expert budget, `--expert-cache 1500`, 1 GiB VRAM
reserve and 5 CPU pool workers, with drafting off. Check the `effective` fields
of each arm and the engine log; configuration alone does not establish placement.

The [310-input comparison](artifacts/qwen-primary-kv-ab-0170/20261128-190235-471/speed.json)
uses three alternating pairs, not a 32K-token prompt. The separate
[24,576-input comparison](artifacts/qwen-primary-kv-ab-0170/20261128-192146-330/speed.json)
uses one pair to exercise history beyond 20,480 positions. Only 32 greedy IDs
are generated per request. Cold starts, prefill/TTFT and decode are distinct.
None of these runs measures expert offload to a second machine.

On 2026-11-28 the 310-ID medians were 10.70 tok/s (all-VRAM KV) and 11.04
tok/s (GPU window); their ranges overlapped. On the 24,576-ID input the one
pair gave 11.96 / 13.61 tok/s and 205.44 / 202.49 s to first token, respectively.
All 32 output IDs matched within each comparison. The long windowed run logged
82.2 MiB of KV block reads from local RAM. Both arms held 1,934 primary GPU
expert slots. The local physical Ethernet adapter reported 1 Gbps; neither
end-to-end bandwidth nor RTT to the other PC was tested.

The [upstream expert-cache helper](https://github.com/Niko1221/Strata/blob/v0.2.23/docs/SECOND_GPU.md)
uses another **locally enumerated CUDA device**. The separate v0.2.22
[cold-pool experiment](#cold-expert-pool-over-lan) uses a worker on the
3060 and sends expert activations and results over TCP.

## Larger payloads

The [Qwen verifier](https://github.com/Niko1221/Strata/blob/v0.2.22/engine/include/strata/core/verify.hpp)
passes `(hc * n_embd + n_embd + hc)` floats per row. For `hc=4`, `n_embd=2560`,
this is 51,216 bytes. Two rows already exceed a 64 KiB message. The benchmark
also measures 8,192 bytes and 102,432 bytes; its 128 KiB slot is a benchmark
limit, not a proposed limit on prompt chunks or verification windows.

The TCP bridge uses one-row activation frames for serial generation,
verification windows for speculative decode, and residual blocks for the
resident text prefill path. A 512-position prefill block carries each input
token ID alongside its residual row. Both endpoints check the block's
position and acknowledge its committed length before serial generation resumes.
