# 附录 2：RTX 3060 12 GB Linux 单机部署 Qwen4-35B-A3B（256K · DFlash2 · 130+ tok/s）与 SSH 远程调试指南

> **定位说明**：本文记录的是 **单机 RTX 3060 Linux**（不经过 Strata Tunnel 双机切分）运行 **PolyStrata + Qwen4-35B-A3B-UD-Q4_K_XL + DFlash2** 并通过 SSH / 局域网鉴权网桥供其他机器调用的完整可复现流程。由于与本仓库共享同一台 Linux 3060 从机装机流程与局域网网桥设计，作为附录收录于此。
>
> **前置条件**：已完成 [附录 1：Linux 推理从机装机与 SSH 配置](3060-linux-setup-and-ssh.md)（驱动、CUDA 13、免密 SSH、`gpu-unlock` 均已就绪）。
>
> **写给本地 AI 助手**：每一步均含精确 CLI、验收信号与常见排错，可直接照步骤执行或定位问题。**全文不含任何真实 API Key 或私有局域网 IP。**

---

## 1. 硬件规格与实测成绩

- **实测机器**：Ubuntu Server（无桌面）、RTX 3060 12 GB（`sm_86`，PCIe Gen4 x16，`gpu-unlock` 开启）、i5-11400F 6C/12T、32 GB DDR4、NVMe SSD。
- **模型组合**：
  - 主模型：`unsloth/Qwen4-35B-A3B-GGUF` 的 **`UD-Q4_K_XL`**（2 分片 GGUF，共 `36.24 GB`，含 PLE 查表；40 层 × 256 专家，top-8 激活）
  - 投机草稿：`RadixArk/Qwen4-35B-A3B-Dflash2`（`model.safetensors`，`790 MB`，加载后仅占 **`230.1 MiB` VRAM**）
- **实测表现**：
  - 上下文：`262,144`（256K），KV：`q8_0`，`--vram-reserve-mib 768`
  - 专家布局：约 `3,500–4,051 / 10,240` 个路由专家常驻 VRAM（`~7.0–7.8 GiB`），其余 `~6,800` 个专家锁在 `13.5 GiB` pinned RAM，**0 SSD 读盘**
  - Decode 速度：开启 DFlash2 后热态稳定 **`130+ tok/s`**，不降智，完整支持多轮代码生成与 Tool Calling。

---

## 第 1 步：在 3060 Linux 上准备 PolyStrata 引擎与 Python 环境

- **在做什么**：部署 PolyStrata（`v0.2.20-poly.14` 或更新的 Linux CUDA 13 `sm_86` 预编译版本），并确认 `.venv` Python 环境和 `strata-poly` 可执行。
- **在 3060 Linux 执行**：
  ```bash
  mkdir -p ~/models ~/qwen4-service
  # 1) 获取 PolyStrata 发布包（含 terminal/ 与 CUDA 13 sm_86 预编译的 strata-poly）
  # 解压到 ~/PolyStrata/terminal/ 后，确认二进制与虚拟环境可执行：
  chmod +x ~/PolyStrata/terminal/engine-poly/strata-poly
  ~/PolyStrata/terminal/engine-poly/strata-poly --help | head -n 10
  ~/PolyStrata/terminal/.venv/bin/python --version
  ```
- **验收信号**：`strata-poly --help` 正常打印参数说明（不报 `libcudart.so` 缺失）。
- **常见报错**：若报 `error while loading shared libraries: libcudart.so.13`，在启动命令前加上：
  ```bash
  export LD_LIBRARY_PATH="/usr/local/cuda/lib64:$HOME/PolyStrata/terminal/.venv/lib/python3.14/site-packages/nvidia/cu13/lib:${LD_LIBRARY_PATH:-}"
  ```

---

## 第 2 步：下载模型与 DFlash2 草稿权重

- **在做什么**：把 `Qwen4-35B-A3B-UD-Q4_K_XL`（2 分片）和 `RadixArk/Qwen4-35B-A3B-Dflash2` 放到 NVMe SSD。
- **CLI 下载命令（在 3060 Linux 上执行，或从 Windows 主机下完后走 5GbE 传过来）**：
  ```bash
  # 安装 huggingface_hub CLI（若未安装）
  pip install -U "huggingface_hub[cli]"

  # 1) 下载主模型 UD-Q4_K_XL（约 36.24 GB）
  hf download unsloth/Qwen4-35B-A3B-GGUF \
    --include "UD-Q4_K_XL/*" \
    --local-dir ~/models/Qwen4-35B-A3B-UD-Q4_K_XL

  # 2) 下载 DFlash2 投机草稿权重（约 790 MB）
  hf download RadixArk/Qwen4-35B-A3B-Dflash2 \
    --include "model.safetensors" "config.json" \
    --local-dir ~/models/Qwen4-35B-A3B-DFlash2
  ```
- **验收信号**：
  ```bash
  ls -lh ~/models/Qwen4-35B-A3B-UD-Q4_K_XL/UD-Q4_K_XL/*.gguf ~/models/Qwen4-35B-A3B-DFlash2/
  # 期望看到：
  #   ...-00001-of-00002.gguf (~24.7 GB)
  #   ...-00002-of-00002.gguf (~11.5 GB)
  #   model.safetensors (~790 MB) 与 config.json
  ```

---

## 第 3 步：启动单机引擎（先裸跑验证，再进 `tmux` 常驻）

- **在做什么**：先用官方核心参数在前台启动一次，肉眼验收专家全进 RAM、DFlash2 加载成功、无 OOM，再用 `tmux` 放到后台常驻。
- **核心引擎参数**：
  ```bash
  CUDA_VISIBLE_DEVICES=0 \
  ~/PolyStrata/terminal/engine-poly/strata-poly --serve \
    --model ~/models/Qwen4-35B-A3B-UD-Q4_K_XL/UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf \
    --max-context 262144 \
    --draft-model ~/models/Qwen4-35B-A3B-DFlash2/model.safetensors \
    --lookup 0 \
    --kv q8_0 \
    --vram-reserve-mib 768 \
    --threads 5
  ```
  > 若通过 PolyStrata `server.py` 托管 OpenAI API，后端建议绑定 `--host 127.0.0.1 --port 18746 --idle-unload 0`，并在配置里设置 `parallel=1`、`max_tokens=16384`、`reasoning_budget_tokens=4096`。

- **启动日志必须看到的 4 条验收信号**：
  1. `DFlash2 drafter loaded (Q4_0, 5 layers, block=8 ... ~230 MiB VRAM)`（DFlash2 已上卡）
  2. `PCIe H2D probe ~25 GB/s -> expert swaps 32`（PCIe Gen4 正常）
  3. `the 68xx experts outside VRAM in ~13.5 GiB of pinned memory`（剩余专家全锁进内存，0 SSD 读盘）
  4. `loaded in 6–11 s; ~3600–4050 of 10240 routed experts in VRAM`（热专家常驻显存）

- **用 `tmux` 后台常驻（断开 SSH 不会停）**：
  ```bash
  tmux new-session -d -s qwen4-256k -c ~/qwen4-service \
    "~/PolyStrata/terminal/.venv/bin/python -u ~/qwen4-service/qwen4-3060-omp.py serve 2>&1 | tee -a ~/qwen4-service/service.log"
  tmux ls
  ```

---

## 第 4 步：两种远程调用与调试方式（SSH 隧道 vs 局域网鉴权网桥）

### 方式 A：最零配置的安全调试——SSH 端口转发（推荐个人快速上手）
不需要暴露 3060 的任何局域网端口，直接在 Windows / Mac 客户端执行：
```powershell
# 把 3060 本机的 127.0.0.1:18746 映射到本地 127.0.0.1:18746
ssh -N -L 18746:127.0.0.1:18746 -i "$HOME\.ssh\id_ed25519_ai_worker" <USER>@10.77.0.2
```
然后在本地客户端把 OpenAI Base URL 填成 `http://127.0.0.1:18746/v1` 即可直接调用。

### 方式 B：局域网多设备常驻接入——鉴权网桥（复用本仓库 `maya_lan_bridge.py` 模式）
如果需要让局域网内其他设备（如 MiniPC / Agent 节点）直接调用，不要把引擎直接监听 `0.0.0.0`，建议采用双层架构：
1. **后端引擎**：仅监听 `127.0.0.1:18746`。
2. **前置网桥**：监听 `<WORKER_LAN_IP>:8081`，实现：
   - 源 IP 白名单（仅放行受信任内网设备）；
   - API Key 鉴权（`Authorization: Bearer <KEY>` 或 `x-api-key: <KEY>`，用 `hmac.compare_digest` 校验，Key 存放在权限 `600` 的本地 `api.key` 文件中，**绝不入库**）；
   - 公开只读 `/health` 与 `/capabilities`，便于客户端自动探活与读取上下文上限。

---

## 第 5 步：命令行实测与 SSH 远程排错清单

### 5.1 一条 `curl` 验证接口与测速
```bash
curl -s http://127.0.0.1:18746/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "qwen4-35b-a3b-ud-q4_k_xl",
    "messages": [{"role": "user", "content": "用 Python 写一个支持 TTL 的线程安全 LRU 缓存类"}],
    "max_tokens": 256,
    "temperature": 0.0
  }' | python3 -m json.tool | head -n 30
```

### 5.2 从 Windows 主机通过 SSH 远程查日志 / 看显存 / 停机
```powershell
# 查看最新引擎日志与速度统计
ssh -i "$HOME\.ssh\id_ed25519_ai_worker" <USER>@10.77.0.2 "tail -n 40 ~/qwen4-service/engine.log"

# 查看 GPU 占用与功耗
ssh -i "$HOME\.ssh\id_ed25519_ai_worker" <USER>@10.77.0.2 "nvidia-smi --query-gpu=memory.used,memory.free,utilization.gpu,power.draw --format=csv"

# 彻底停止单机服务（切回 Strata Tunnel / Maya 双机前务必执行，确保显存归零）
ssh -i "$HOME\.ssh\id_ed25519_ai_worker" <USER>@10.77.0.2 "tmux kill-session -t qwen4-256k 2>/dev/null || true; pkill -f 'strata-poly' 2>/dev/null || true; sleep 2; nvidia-smi --query-gpu=memory.used,memory.free --format=csv,noheader"
```

### 5.3 常见故障排查（交给 AI 助手时直接贴日志即可）
- **速度掉到 `30 tok/s` 以下**：检查 `engine.log` 中 `DFlash2` 是否加载成功、以及系统可用内存是否够放 `13.5 GiB` pinned RAM（若不足会退化成读 SSD）。
- **加载报 `out of memory`**：先执行 `nvidia-smi` 看是否有旧的 `strata` / `maya-ds4` / `strata-poly` 残留进程占显存；若显存干净仍报 OOM，把 `--vram-reserve-mib` 从 `768` 调整到 `1024`。
- **切回双机 Strata Tunnel 报 `native dense upload ... out of memory`**：忘记停掉本单机服务的 `strata-poly`，执行 5.2 中的停机命令确认 `memory.used` 回到 `~1 MiB` 后再启动双机。
