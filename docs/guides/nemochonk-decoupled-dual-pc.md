# Mistral 5 Nano (`NemoChonk-Nano-95B-A7B-Preview`) 解耦双机部署与实测指南（v0.7.5）

> **适用拓扑**：主节点 Windows 11（RTX 5070 12 GB GDDR7 + 64 GB DDR5，AVX-512）+ 从节点 Ubuntu Linux（RTX 3060 12 GB GDDR6 + 32 GB RAM），5GbE 网线直连（`10.77.0.1 <-> 10.77.0.2`）。  
> **核心策略**：**不把主模型跨 `--rpc` 切开**，而是把 **95B 主模型锁死在主卡（`--device CUDA0` + `-cmoe --moe-cache-mib` + `-lm dio`）**，仅把 **`3.14 GB` BF16 视觉头（`mmproj`）独占卸载到从机 3060 显存（`--mmproj-device RPC0`）**。

---

## 1. 为什么“解耦双机”反杀传统 `--rpc` 切层？

在 RTX 5070 (12 GB, 672 GB/s) + RTX 3060 (12 GB, 360 GB/s) 5GbE 实测中，同权重（`49.71 GB` 原生 MXFP4 专家，`ctx=16384..131072`）下 4 种部署方式的正面对比：

| 方案 | 启动就绪 | 5070 / 3060 显存 | 中文 Decode (`tg`) | 代码 Decode (`tg`) | 3.9K 预填充 (`pp`) | 视觉 (`mmproj-BF16`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| 1. 传统双机 `--rpc` + `-fit on`（静态切层） | `~61 s` | `11.3G / 10.9G` | `26.47 t/s` | `26.49 t/s` | `175.4 t/s` | 未挂 |
| 2. 双机 `--rpc` + `-cmoe --moe-cache-fit` | `23.2 s` | `10.6G / 9.2G` | **`4.40 t/s`** *(崩)* | **`5.09 t/s`** *(崩)* | `359.5 t/s` | 未挂 |
| 3. 5070 单机 + `--moe-cache-mib 4672` + `share 0.90` | `16.8 s` | `11.4G / 空闲` | **`44.09 t/s`** | **`43.59 t/s`** | **`894.4 t/s`** | CPU `--no-mmproj-offload` (`2.01 s`) |
| **4. 解耦双机方案 B（主卡 `CUDA0` + 从卡 `RPC0` 视觉，128K FP8 KV）** | **`27–28 s`** | **`11.4G / 4.1G`** | **`37.7–44.5 t/s`** | **`43.9 t/s`** | **`890+ t/s`** | **3060 GPU `RPC0`（0 占主卡显存与内存，图解 `1.35–2.56 s`）** |

**底层物理原因**：
1. 传统 `--rpc` 在 72 个子层间做细粒度同步，还要把 3060 较低带宽（360 GB/s）和 5GbE TCP RTT 塞进关键路径；一旦开 `--moe-cache-fit` 跨网线动态换入专家（`580 MB/s` vs PCIe `15–28 GB/s`），Decode 直接掉到 `4–5 t/s`。
2. `NemoChonk-Nano-95B` 的非专家主干仅占 **`4.38 GB`**，128K 上下文在原生 **FP8 KV（`-ctk f8_e4m3 -ctv f8_e4m3`）** 下仅占 **`~640 MiB`**（32 层 GDP 线性注意力 + 8 层 DSA 稀疏注意力，直接命中 `sm_120a` 已编译好的原生 FlashAttention FP8 向量核，避开非对称 `q8_0-q4_0` 回退反量化 `f16` 的慢路径），5070 单卡完全装得下主干 + 128K KV + `3,264 MiB` 动态热专家 LRU 缓存；配合 `-lm dio` 锁页直传与 `--moe-cache-cpu-share 0.90`（9600X AVX-512 实测 `41.6 GiB/s`），纯文本直冲 `40–44 t/s`、预填充近 `900 t/s`。
3. 此时把 `3.14 GB` 的 `mmproj-BF16.gguf` 通过 **`--mmproj-device RPC0`** 单独扔给闲着的 3060 显存，**主卡零显存损失、零内存损失、文本推理零 RPC 通信**，同时读图享受 3060 独立 CUDA 加速。

---

## 2. 模型选型：首推 Unsloth `UD-Q4_K_XL`

- 官方仓库：[unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF](https://huggingface.co/unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF)
- 所需 3 个文件（放在同一目录）：
  1. `UD-Q4_K_XL/NemoChonk-Nano-95B-A7B-Preview-UD-Q4_K_XL-00001-of-00002.gguf`（`46.12 GB`）
  2. `UD-Q4_K_XL/NemoChonk-Nano-95B-A7B-Preview-UD-Q4_K_XL-00002-of-00002.gguf`（`3.59 GB`）
  3. `mmproj-BF16.gguf`（`3.14 GB`）
- **为什么强烈建议用 Unsloth `UD-Q4_K_XL` 而不是早期社区转换版**：
  - 保留原版无损 **MXFP4** 路由专家（总重仅 `49.71 GB`，100% 装入 5070 显存 + 64 GB DDR5，零 SSD 读盘）；
  - **原生内置完整 Mistral v15 Jinja 模板**（`[TOOL_CALLS]` / `[ARGS]` / `[THINK]` / `[IMG]` 与 `<__media_...__>` 视觉占位符），只需 `--jinja` 即可开箱支持结构化 `tool_calls`、`reasoning_content` 拆分和视觉输入，无需外挂 `.jinja`。

---

## 3. 引擎准备（`ggml-org/llama.cpp` ≥ `f76d439`）

可直接下载本仓 **Release `v0.7.5`** 预编译包（Windows `sm_120a` + Linux `sm_86`），或双边锁定同一主线 commit 自行编译（需已含 PR `#34318` `--moe-cache-fit`、PR `#35028` NemoChonk、PR `#35052` MTP）：

### Linux 从机（以 RTX 3060 `sm_86` 为例）
```bash
git clone --depth 20 https://github.com/ggml-org/llama.cpp.git ~/src/llama.cpp-nemochonk
cd ~/src/llama.cpp-nemochonk
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DGGML_CUDA=ON -DGGML_RPC=ON -DCMAKE_CUDA_ARCHITECTURES=86 \
  -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_UI=OFF
cmake --build build --target ggml-rpc-server -j 10
```
*(注：新版 `llama.cpp` 的 RPC 服务端目标名已更名为 `ggml-rpc-server`。)*

### Windows 主机（以 RTX 5070 `sm_120` + AVX-512 为例）
在 VS 2022 `vcvars64.bat` 环境下：
```bat
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release ^
  -DGGML_CUDA=ON -DGGML_RPC=ON ^
  -DGGML_AVX512=ON -DGGML_AVX512_VBMI=ON -DGGML_AVX512_VNNI=ON ^
  -DCMAKE_CUDA_ARCHITECTURES=120 ^
  -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_UI=OFF
cmake --build build --target llama-server ggml-rpc-server -j 10
```
*(避坑：若使用精简版 CUDA Toolkit 缺少 `nvml.h`，从完整 CUDA 环境拷贝官方 `nvml.h` 至 `ggml/src/nvml.h` 即可零修改通过编译。)*

---

## 4. 一键配置、启动与 `:8765` 双机实时监控

1. 复制模板并填写本机路径与从机 SSH 信息：
   ```powershell
   mkdir .local -Force | Out-Null
   copy examples\nemochonk-dual.example.json .local\nemochonk-dual.json
   ```
2. 一键拉起（自动确保从机 `ggml-rpc-server -d CUDA0 -c` + 启动 `:8765` 双机监控页 + 启动主机 `llama-server`）：
   ```powershell
   python serve-nemochonk-dual.py --config .local\nemochonk-dual.json
   ```
3. 访问入口（主节点与同网段客户端均可直连）：
   - **OpenAI API**：`http://<主机局域网IP>:8080/v1`（模型别名 `NemoChonk-Nano-95B-A7B-UD-Q4_K_XL`）
   - **llama.cpp WebUI**：`http://<主机局域网IP>:8080/`
   - **双机实时监控页（同时显示主/从机显存、温度、功耗、内存与实时 `tok/s` 曲线）**：`http://<主机局域网IP>:8765/`（JSON 接口 `/metrics`）
4. 一键双边停止并核验显存归零：
   ```powershell
   python serve-nemochonk-dual.py --config .local\nemochonk-dual.json --stop
   ```

---

## 5. 参数调优与安全备忘

- **不要混用 `-ot` 和 `--moe-cache-mib`**：保持 `-cmoe` 让 MoE 缓存接管全部路由专家。
- **KV Cache 请用对称原生向量核（推荐 `-ctk f8_e4m3 -ctv f8_e4m3`）**：`llama.cpp` 默认编译了 `f8_e4m3-f8_e4m3`、`q8_0-q8_0`、`q4_0-q4_0`、`f16-f16`、`bf16-bf16`；若传非对称 `q8_0-q4_0` 会触发 `no FlashAttention vector kernel compiled ... converting K and V to f16 instead (slow)`。
- **12 GB 主卡在 128K FP8 KV 下的缓存安全值**：`-fit off --moe-cache-mib 3264 --moe-cache-cpu-share 0.90`（满载留约 `340–390 MiB` 显存防 Windows WDDM 溢出共享内存；若只开 16K 上下文可拉高至 `4544 MiB`）；3060 显存宽裕，已放开 `--image-max-tokens 3025`。
- **安全边界**：`ggml-rpc-server` 仅绑定 5GbE 私有直连 IP（如 `10.77.0.2`），切勿暴露至公网或不可信网络；`:8765` 监控页默认仅放行 `allowed_lan_cidrs` 白名单。
