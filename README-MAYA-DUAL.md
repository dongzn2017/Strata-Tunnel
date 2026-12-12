# Project Maya 双机推理策略与实测报告（RTX 5070 + RTX 3060 / DeepSeek-V4.1-Flash UD-IQ1_M & UD-IQ2_XXS）

本文档记录在 `C:/Work/strataTunnel` 中基于 [Project Maya](upstream/project-maya) 部署 **DeepSeek-V4.1-Flash-1017**（从 `UD-IQ2_XXS` 演进至 **`UD-IQ1_M` + 复用 Q5_K `00006` Engram**）的双机推理架构、全量对照实测数据、物理瓶颈根因分析、最终固化策略（`A 11:29` + `--experts 5` + `MAYA_DS4_DISK_SKIP_W=0.25` + `128K` 上下文 + `low` 思考）以及日常启停与局域网接入方式。

---

## 1. 硬件拓扑与模型规模

### 1.1 双机硬件与网络
| 节点 | 主机名 / LAN IP | 5G 直连 IP | GPU / 显存 | CPU / 内存 | 存储（模型盘） | 可用权重池 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **主节点 `5070`** | `DESKTOP-T0R57I6`<br>`192.168.0.157` | `10.77.0.1/30` | RTX 5070 12 GB (`sm_120`, PCIe `28.9 GB/s`) | Ryzen 5 9600X (6C/12T)<br>64 GB DDR5 | 双 NVMe (`D:` + `E:`) | ~60 GB（`~3.2 GB` VRAM 专家 + `~56 GB` RAM Store） |
| **副节点 `3060`** | `DESKTOP-N8E4DDA`<br>`192.168.0.80` | `10.77.0.2/30` | RTX 3060 12 GB (`sm_86`, PCIe Gen4 x16) | Core i5-11400F (6C/12T)<br>32 GB DDR4 | 单 NVMe (`D:`, S660) | ~28 GB（`~6.4 GB` VRAM 专家 + `~21 GB` RAM Store） |
| **客户端 `255`** | `WIN-4TCH7EC6A7H`<br>`192.168.0.184` | — | 局域网调用端（OMP / `monitor5070.mjs`） | — | — | 通过 `192.168.0.157:8080` / `:8081` 访问 |

- **5G 直连实测**：`10.77.0.1 <-> 10.77.0.2` 单流 `4.74 Gbps`，推理期间跨机同步 1 路压缩 FP4 KV 源（`92,192 B/row`）和隐藏状态，整轮 160–763 tokens 生成的网络耗时仅 **`0.02 – 0.17 s`**（几乎零瓶颈）。

### 1.2 模型与内存硬账
- **当前固化模型**：`DeepSeek-V4.1-Flash-1017 UD-IQ1_M`（前 4 片 `139.8 GB` + 复用现有 `UD-IQ2_XXS-00006-of-00006.gguf` Q5_K Engram `135.17 GB`，省去 110.6 GB 重复下载）。
  - 路由专家总规模：**15,360 颗干线专家，合计 `132.21 GB`**（对比旧 `UD-IQ2_XXS` 的 `157.2 GB` 缩小 16%，Dense 权重降至 `6.34 GB`，**95% 热门路由流量仅占 `75.2 GB`**，双机 `~88 GB` 权重池共装入 **`8,058` 颗专家**，覆盖 92%+ 活跃路由）。
- **草稿模型**：官方轻量级 `DSpark-XS2`（`4.25 GB`，Dense 仅占 `0.75 GB` 显存，5 步草稿接受率 `84%–96%`）。
- **KV Cache 占用**：FP4 共享 KV 源，64K 下每机仅 `0.06 GB`，**当前固化 `128K`（`--max-context 131072`）每机仅 `~0.12 GB`**，不构成显存瓶颈。

---

## 2. 最终固化策略：`Scheme A 11:29` + `--experts 5` + `DISK_SKIP_W=0.25`

### 2.1 切分与职责
- **`3060` Front（`0..10` 层，11 层，无损）**：
  - 环境变量：`MAYA_MIXED_FRONT=11`、`DS4_STORE_ROOM_GB=6`、`--reserve-mib 800`、`--experts 5`、`--dspark on`、`--prefill-chunk 4096`。
  - 开启 `PCIe lane`（`D:/Models/ds4-iq2xxs/maya-ds4/lane-times.txt` 为 `lane on`），前 11 层路由集中、VRAM+RAM 常驻率高（命中率 `88%–90%`），**保持 0 跳过（无损精度）**，每轮仅读盘 `~1.7 GB`。
- **`5070` Part Server（`11..39` 层 + LM Head + DSpark，端口 `10.77.0.1:8092`）**：
  - 环境变量：`DS4_STORE_ROOM_GB=4`、`MAYA_DS4_DENSE_REQ=q5_k`（重压缩 190 个 Dense 矩阵省出 `0.84 GB` 显存）、`DS4_BORROW=0`、`MAYA_DS4_DISK_SKIP_W=0.25`（默认，可调）。
  - 参数：`--part-from 11 --part-serve 8092 --reserve-mib 600 --experts 5 --ssd-cache auto --ssd-policy lfu --dspark on --prefill-chunk 4096`。
  - `5070` 统一对外提供 WebUI / OpenAI / Anthropic API（`0.0.0.0:8080`）与 `255` 兼容监控/转发桥（`192.168.0.157:8081`）。

### 2.2 为什么选 `A 11:29` + `DISK_SKIP_W=0.25`？
1. **为什么不倒过来放（`5070` 前 28 + `3060` 后 12）**：后段连带 `LM Head` 和 `DSpark` 会压在慢机器 `3060` 上，且深层专家分布极散；实测 `B1 28:12` 中 `3060` 跑 12 层比 `5070` 跑 28 层还慢。
2. **为什么不开 `DISK_SKIP_W` 时双机几乎看不到提速**：两台机总权重池仅 `~88 GB`，远小于 `157.2 GB` 模型；`5070` 后 29 层仍有 **55% 专家落在 SSD 上**（单轮读盘 `17.4 GB`，占总耗时 **81.5%**），加上 Decode（Batch=1）严格串行，双机基线被钉死在 `7.8–13.1 tok/s`。
3. **为什么 `MAYA_DS4_DISK_SKIP_W=0.25` 有效**：它只在 Decode 阶段生效，**内存和显存里的专家 100% 照算，落盘但权重高的核心专家也照常读盘**，只精准跳过「既不在内存、权重占比又低于 25%」的冷专家，把 `5070` 耗时直接砍掉 **43%**，同时代码生成与 JSON Tool-Call 保持准确。

---

## 3. 全量受控实测数据汇总

### 3.1 切分方向与 DSpark 开关对照（`DS4_BORROW=0`，`MAYA_DS4_DISK_SKIP_W=0`）
| 配置方案 | 切分方式 | Turn 1 短冷 Decode | Turn 2 长 1294-tok TTFT / Decode | Turn 3 短热 Decode | 关键现象 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **5070 单机 (`DSpark off`)** | 40 层单跑 | `5.14 – 6.21 tok/s` | — | 校准均值 `7.53 tok/s` | 无草稿单字吐，全靠 SSD 硬扛 |
| **5070 单机 (`DSpark on, exp=5`)** | 40 层单跑（`52` VRAM + `4,481` RAM） | `10.42 tok/s` | — | `12.86 – 15.11 tok/s` | 单机热态已接近物理极限 |
| **B1 `28:12` (`DSpark off`)** | `5070` `0..27` + `3060` `28..39` | `8.60 tok/s` | `13.90 s` / `8.18 tok/s` | `9.43 tok/s` | 关 DSpark 降速 25%–33% |
| **B1 `28:12` (`DSpark on, exp=5`)** | `5070` `0..27` + `3060` `28..39` | `11.15 tok/s` | `15.11 s` / `8.15 tok/s` | `12.55 tok/s` | 3060 扛后 12 层耗时 `7.33 s > 5070 6.90 s` |
| **B2 `30:10` (`DSpark on, exp=5`)** | `5070` `0..29` + `3060` `30..39` | `11.39 tok/s` | `14.14 s` / `8.17 tok/s` | `12.04 tok/s` | 5070 VRAM 专家暴跌至 `147` 颗 |
| **A `12:28` (`DSpark off`)** | `3060` `0..11` + `5070` `12..39` | `7.19 tok/s` | `16.12 s` / `6.38 tok/s` | `8.13 tok/s` | 关 DSpark 暴跌 ~40% |
| **A `12:28` (`DSpark on, exp=5`)** | `3060` `0..11` + `5070` `12..39` | `12.32 tok/s` | `14.01 s` / `8.23 tok/s` | `13.04 – 13.71 tok/s` | 3060 极轻松，瓶颈全在 5070 后段 |
| **A `11:29` (`DSpark on, exp=6`)** | `3060` `0..10` + `5070` `11..39` | `9.84 tok/s` | `15.90 s` / `7.22 tok/s` | `11.10 tok/s` | 5070 余显存 524 MiB 偏紧 |
| **A `11:29` (`DSpark on, exp=5`)** | `3060` `0..10` + `5070` `11..39` | `12.03 tok/s` | `13.94 – 14.03 s` / `8.16 tok/s` | `13.16 tok/s` | 无损/轻损最优平衡点 |

### 3.2 Windows 无缓冲直读实测（`5070` 单机，`DS4_STORE_UNBUFFERED=0 vs 1`）
| 档位 | 生效状态 | 预加载 55.1 GB | 单颗读盘延迟 | Turn 1 冷态 Decode | Turn 2 热态 Decode | 结论 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `DS4_STORE_UNBUFFERED=0`（默认） | `reads through the page cache` | `10.6 s` | `1.29 – 1.98 ms` | `7.80 tok/s` | **`8.90 tok/s`** | **保留默认 `0`** |
| `DS4_STORE_UNBUFFERED=1` | `reads past the page cache` | `9.5 s` | `1.29 – 2.04 ms` | **`8.29 tok/s`** | `8.40 tok/s` | 失去系统热页兜底，总体打平 |

### 3.3 `MAYA_DS4_DISK_SKIP_W` 梯度实测（同套题目背靠背对照，双机 `A 11:29` + `3060 lane on`）
| 配置 | Turn 1 冷态纯 Decode | Turn 2 热态写代码纯 Decode | Turn 3 Tool-Call 纯 Decode | `5070` 前 2 轮耗时 | 质量与 Tool-Call 抽检 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **5070 单机基线** (`exp=5, skip=0`) | `7.80 tok/s` (Prefill `3.9 s`) | `8.90 tok/s` (Prefill `4.2 s`) | — | 单机全担 | 正常 |
| **双机基线** (`exp=5, skip=0`) | `7.84 tok/s` (Prefill `1.2 s`) | `9.60 tok/s` (Prefill `0.8 s`) | — | `29.01 s` | 正常 |
| **`exp=6` + `DISK_SKIP_W=0.18`** | `9.00 tok/s` (+15%) | `12.64 tok/s` (+32%) | `9.50 tok/s` | `21.41 s` (-26%) | 完整准确、Tool-Call 精准 |
| **`exp=5` + `DISK_SKIP_W=0.20`** | `11.01 tok/s` (+40%) | `13.49 tok/s` (+41%) | `11.76 tok/s` | `19.14 s` (-34%) | 完整准确、Tool-Call 精准 |
| **`exp=5` + `DISK_SKIP_W=0.25`（默认固化）** ⭐ | **`12.54 tok/s` (+60%)** | **`15.63 tok/s` (+63%)** | `11.88 tok/s` | **`16.52 s` (-43%)** | 代码简洁准确、Tool-Call 精准 |
| **`exp=5` + `DISK_SKIP_W=0.35`** | **`13.71 tok/s` (+75%)** | **`15.74 tok/s` (+64%)** | **`14.05 tok/s`** | **`15.43 s` (-47%)** | 冒烟正常，热态已触顶（不建议默认） |

### 3.4 `UD-IQ2_XXS` vs `UD-IQ1_M`（复用 Q5_K `00006` Engram）同题背靠背实测（双机 `A 11:29` + `3060 lane on`）
| 量化与配置 | 双机常驻专家池（`3060` + `5070`） | Turn 1 冷态解释 | Turn 2 热态写代码 | Turn 3 OpenAI Tool-Call | DSpark 接受率（T2） |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`UD-IQ2_XXS`** (`exp=5, skip=0`) | `7,090` 颗 | 墙钟 `7.38` / Decode `7.84 tok/s` | 墙钟 `9.16` / Decode `9.60 tok/s` | — | `91.2%` |
| **`UD-IQ1_M`** (`exp=5, skip=0`) | **`8,058` 颗**（+968） | 墙钟 **`8.36 tok/s`** (+13%) | 墙钟 **`11.13 tok/s`** (+22%) | `ok=True` (`18.78 s`) | — |
| **`UD-IQ2_XXS`** (`exp=5, skip=0.25`) | `7,090` 颗 | 墙钟 `11.65` / Decode `12.54 tok/s` | 墙钟 `13.67` / Decode `15.63 tok/s` | Decode `11.88 tok/s` (`ok=True`) | `84.6%` |
| **`UD-IQ1_M`** (`exp=5, skip=0.25`) ⭐ | **`8,058` 颗**（`3060` 命中 `90.3%`） | 墙钟 `11.52` / Decode **`12.36 tok/s`** | 墙钟 **`16.56`** / Decode **`17.82 tok/s`**（峰值 **`18.3`**） | Decode **`15.22 tok/s`** (+28%, `ok=True`) | **`92.9%`** (`117/126`) |

### 3.5 16K 截断排查、防过度思考与 56 轮真实对话耗时拆解
- **过度思考与 16K 截断根因**：此前 `reasoning_effort: "medium"` 在 DeepSeek-V4.1 模板中会被映射为 `high`，而 `"low"` 也仅映射到 `50/100`，叠加反复自我回溯（`Wait... Actually...`）容易把输出额度耗尽在 `<think>` 里。
- **现行固化参数（v0.6.0）**：`--max-context 131072`（128K）、`--reasoning-effort 15`（数值档 15/100）、`--thinking-budget 1024`（1K 思考软上限）、`--think-loop-max 2`（回溯熔断：出现 2 次自我回溯后在句尾自动闭合 `</think>`）、`--max-tokens 16384`、采样 `temperature=0.6 / top_p=0.95 / min_p=0.05 / presence_penalty=0.4`、`MAYA_DS4_KEEP_THINKING=1`。
- **56 轮真实对话日志耗时拆解**（来源：`C:/Work/strataTunnel/.local/maya-dual-front.log`，`UD-IQ1_M`，`A 11:29`）：
  - 实际吐字速度 **`15–21 tok/s`**（最长单轮 6,216 tokens 实测 **`19.73 tok/s`**）。
  - 单步耗时拆解：**5070 主机侧占 `71.8% – 79.5%`**，**3060 副机侧占 `19.6% – 29.6%`**，**5G 直连网络仅占 `0.12% – 0.30%`**。结论：主机（5070 后 29 层读盘与计算）仍是绝对瓶颈，副机与 5G 链路均有充足余量。

### 3.6 本机三引擎横向选型（5070 + 3060）
| 引擎 / 模型 | 拓扑与上下文 | 实测速度 | 适用场景 |
| :--- | :--- | :--- | :--- |
| **Basalt v0.7.3 + `Qwen4-35B-A3B-NVFP4.basalt`** | 5070 单卡，256K (`K8V4`, `PLE RAM`, `0.0 GiB` SSD) | **`178 – 310.6 tok/s`**（Prefill `2,317 tok/s`） | 日常极速编码、快速问答、轻量 Agent（注：Basalt 不支持 `sm_86` 3060 跨卡） |
| **Project Maya + `DeepSeek-V4.1-Flash UD-IQ1_M`** | 3060 (`0..10`) + 5070 (`11..39+head+DSpark`)，128K | **`15 – 21 tok/s`** | 复杂架构推理、大模型代码/Tool-Call |
| **Strata Dual + `Qwen3.8-Flash-Next`** | 5070 + 3060 双机，`--thinking-budget 2048` | 快于 Maya，支持多模态视觉 | 需要多模态视觉输入或中量级双机推理 |

---

## 4. 物理瓶颈与后续演进方向

1. **为什么之前“双机 + 三块 SSD”跑不出倍数级加速**：
   - **容量天花板**：157.2 GB 专家 > 双机 88 GB 可用权重池，躲不开 SSD；
   - **按层串行（Batch=1）**：3060 算 0..10 层时 5070 闲着，5070 算 11..39 层时 3060 闲着，两台机的 SSD 轮流读盘不能叠加；
   - **单盘小块随机读**：按 GGUF 文件分放 `D:`/`E:` 时，单颗 10 MB 专家仍只落在单块盘上，延迟 `1.3–2.0 ms`。
2. **未来突破天花板的两种硬路径**：
   - **硬件 / OS 路线（吃满 157 GB 大模型）**：在 `Linux` 下把双 NVMe 组 **RAID-0 条带化 + 原生 `O_DIRECT`**（把单颗 10 MB 读盘拆到两块盘并行读），或扩容系统内存把 SSD 踢出热路径；
   - **模型路线（吃满现有 `64+32 GB` 双机内存）**：运行总专家规模在 **80–95 GB 以内** 的 MoE 模型，让双机拼内存池后实现接近 0 读盘，此时双机层切分才能爆发 2x–3x 的无损提速。

---

## 5. v0.6.0 脚本化运维工具链与一键启停

### 5.1 配置文件解耦
- 模板：`C:/Work/strataTunnel/examples/maya-dual.example.json`
- 本机配置（gitignored）：`C:/Work/strataTunnel/.local/maya-dual.json`（集中管理双机 IP、SSH 密钥、CUDA 路径、模型路径与三档预设，消除脚本内硬编码）。

### 5.2 启停与预设命令（位于 `C:/Work/strataTunnel`）
```bat
:: 日常默认启动（balanced 预设：A 11:29, --experts 5, --disk-skip-w 0.25, 128K, effort=15, think=1024）
C:\Work\strataTunnel\Start-Maya-Dual.cmd

:: 一键切换三档预设（fast / balanced / full）
C:\Work\strataTunnel\Start-Maya-Dual.cmd --preset fast
C:\Work\strataTunnel\Start-Maya-Dual.cmd --preset balanced
C:\Work\strataTunnel\Start-Maya-Dual.cmd --preset full

:: 单项微调覆盖（例如调整回溯熔断或长上下文分块）
C:\Work\strataTunnel\Start-Maya-Dual.cmd --disk-skip-w 0.20 --think-loop-max 2
C:\Work\strataTunnel\Start-Maya-Dual.cmd --long-ctx

:: 一键停机并自动清理 5070 与 3060 双端残留进程
C:\Work\strataTunnel\Stop-Maya-Dual.cmd

:: 独立启动 Basalt v0.7.3 + Qwen4-35B-A3B（5070 单卡 256K / K8V4 / 32K 输出 / 8K 思考）
C:\Work\strataTunnel\Start-Basalt-Qwen4.cmd
C:\Work\strataTunnel\Stop-Basalt-Qwen4.cmd
```

### 5.3 诊断、自动切层与跨机同步工具
```bat
:: 1. 双机体检：检查 5G/2.5G 网卡协商速率与 WoL、SSH/RTT、GPU/PCIe/lane-times.txt 及双端 --pack-info
python C:\Work\strataTunnel\maya-doctor.py

:: 2. 自动切层扫描与主副机瓶颈拆解（自动扫 3060 前置层数并输出主/副/网络耗时占比）
python C:\Work\strataTunnel\maya-tune-cut.py --cuts 10,11,12 --preset fast

:: 3. 5GbE 跨机模型同步（自动跳过 Engram 00006 并剥离 e_drive/ 盘符前缀）
python C:\Work\strataTunnel\maya-sync.py --skip-engram
```

### 5.4 局域网与 `255`（`192.168.0.184`）接入端点
- **WebUI**：`http://127.0.0.1:8080/` | `http://192.168.0.157:8080/`
- **实时监控页**：`http://192.168.0.157:8080/#monitor`
- **OpenAI / Anthropic API**：`http://192.168.0.157:8080/v1`（模型 ID：`deepseek-v4.1-flash`，`n_ctx = 131072` / 128K，默认 `reasoning_effort = 15`、`thinking_budget = 1024`、`max_tokens = 16384`）
- **通用 `:8081` 兼容监控与转发桥（支持 Maya / Basalt / Strata）**：`http://192.168.0.157:8081/capabilities` | `http://192.168.0.157:8081/metrics` | `http://192.168.0.157:8081/v1`

### 5.5 核心脚本、补丁与日志路径
- 配置模块：`C:/Work/strataTunnel/maya_dual_config.py`、`C:/Work/strataTunnel/examples/maya-dual.example.json`、`C:/Work/strataTunnel/.local/maya-dual.json`
- Maya 启动/停止：`C:/Work/strataTunnel/Start-Maya-Dual.cmd`、`C:/Work/strataTunnel/Stop-Maya-Dual.cmd`、`C:/Work/strataTunnel/serve-maya-dual.py`
- 运维工具：`C:/Work/strataTunnel/maya-doctor.py`、`C:/Work/strataTunnel/maya-tune-cut.py`、`C:/Work/strataTunnel/maya-sync.py`
- 3060 桥接与 LAN 桥：`C:/Work/strataTunnel/maya_3060_front_shim.py`、`C:/Work/strataTunnel/maya_lan_bridge.py`
- Basalt 独立启动：`C:/Work/strataTunnel/Start-Basalt-Qwen4.cmd`、`C:/Work/strataTunnel/Stop-Basalt-Qwen4.cmd`、`C:/Work/strataTunnel/serve-basalt-qwen4.py`
- 上游补丁：`C:/Work/strataTunnel/patches/maya-think-loop-breaker.patch`（`MAYA_DS4_THINK_LOOP_MAX` 思考回溯熔断与请求级 `thinking_budget` 覆盖）
- 运行日志：`C:/Work/strataTunnel/.local/maya-dual-part.log`、`C:/Work/strataTunnel/.local/maya-dual-front.log`、`C:/Work/strataTunnel/.local/maya-dual-server.log`、`C:/Work/strataTunnel/.local/maya-dual-lan-bridge.log`
