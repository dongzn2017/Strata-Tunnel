# 附录 1：Linux 推理从机（RTX 3060）装机、双网卡 5GbE、SSH 调试与 `gpu-unlock` 完整复现指南

> **适用目标**：把一台 RTX 3060 12 GB（或任意 NVIDIA 独立显卡主机）从零装成无桌面 Ubuntu Server 推理节点，既可作为 **Strata Tunnel（Qwen3.8） / Project Maya（DeepSeek-V4.1-Flash）** 的 Win + Linux 双机从机，也可单机独立运行 **Qwen4-35B-A3B（130+ tok/s）**。
>
> **写给本地 AI 助手**：本文按「**第 N 步 → 在做什么 → 可直接执行的 CLI → 验收信号 → 失败排查**」编写。若用户在某一步卡住，AI 助手只需对照该步的验收信号与报错日志逐项修复即可，无需猜测环境状态。

---

## 第 0 步：硬件与网络拓扑规划

典型双机家庭/工作室拓扑（占位符请按实际替换）：

| 节点 | 系统 | 局域网管理口（接路由器） | 高速直连口（网线直连） | 角色 |
| :--- | :--- | :--- | :--- | :--- |
| 主机（示例 RTX 5070） | Windows 11 | `<HOST_LAN_IP>/24` | `10.77.0.1/30`（5GbE / 2.5GbE） | Head / 调度机 / SSH 控制端 |
| 从机（示例 RTX 3060） | Ubuntu Server（无桌面） | `<WORKER_LAN_IP>/24` | `10.77.0.2/30`（5GbE / 2.5GbE） | Tail / 独立推理节点 |

**为什么换 Linux？**
- 去掉 Windows WDDM 桌面显存占用，RTX 3060 12 GB 空载可用显存达 `~11.9 GiB`（比 Windows 多 ~1 GiB）。
- 原生 `O_DIRECT`、更稳的 5GbE 吞吐（实测 `580–593 MB/s`）、支持 `gpu-unlock` 开机自启，且无系统弹窗或自动重启打断推理。

---

## 第 1 步：安装 Ubuntu Server 并开启 OpenSSH

- **在做什么**：安装最小化 Ubuntu Server（推荐 24.04 LTS 或 25.x/26.x Server），安装向导中勾选 **Install OpenSSH server**，不装桌面环境，不装多余 Snap。
- **装完首次登录 Linux 本机，执行基础工具安装**：
  ```bash
  sudo apt update
  sudo apt install -y build-essential cmake ninja-build git curl wget tmux htop ethtool iperf3 python3 python3-venv python3-pip
  ```
- **验收信号**：
  ```bash
  ip -br link     # 能看到两张网卡（例如 enp3s0 和 enp4s0）
  systemctl is-active ssh   # 输出 active
  ```

---

## 第 2 步：配置双网卡 Netplan（管理口上网 + 5GbE 静态直连）

- **在做什么**：固定两张网卡名称（按 MAC 绑定，防止重启后网口漂移）：
  - `eth-lan`：接路由器 DHCP（或静态内网 IP），负责上网与局域网 API 访问；
  - `eth-5g`：直连 Windows 主机，静态 `10.77.0.2/30`，**不配默认网关**，避免抢走上网路由。
- **第 2.1 步：查两张网卡的 MAC 地址与当前速率**：
  ```bash
  ip -br link
  # 记下管理口 MAC (<LAN_NIC_MAC>) 和 5G 直连口 MAC (<5G_NIC_MAC>)
  ```
- **第 2.2 步：备份旧 Netplan 并写入 `/etc/netplan/01-worker-net.yaml`**：
  ```bash
  sudo mkdir -p /etc/netplan/backup
  sudo mv /etc/netplan/*.yaml /etc/netplan/backup/ 2>/dev/null || true

  sudo tee /etc/netplan/01-worker-net.yaml >/dev/null <<'EOF'
  network:
    version: 2
    renderer: networkd
    ethernets:
      eth-lan:
        match:
          macaddress: "<LAN_NIC_MAC>"
        set-name: eth-lan
        dhcp4: true
        optional: true
      eth-5g:
        match:
          macaddress: "<5G_NIC_MAC>"
        set-name: eth-5g
        addresses:
          - 10.77.0.2/30
        mtu: 1500
        optional: true
  EOF

  sudo chmod 600 /etc/netplan/01-worker-net.yaml
  sudo netplan generate
  sudo netplan apply
  ```
- **第 2.3 步：Windows 主机侧直连网卡设置**：
  - 在 Windows「网络连接」里给 5GbE 直连口设静态 IP：`10.77.0.1`，子网掩码 `255.255.255.252`（`/30`），**默认网关留空**，MTU 保持 `1500`。
- **验收信号**：
  ```bash
  # 在 Linux 从机：
  ip -br addr
  ethtool eth-5g | grep -E "Speed|Link detected"
  # 期望：Speed: 5000Mb/s (或 2500Mb/s), Link detected: yes

  # 测 5GbE 实测带宽（Linux 启动服务端，Windows 跑客户端）：
  iperf3 -s -B 10.77.0.2 -1
  # 在 Windows 主机运行：iperf3 -c 10.77.0.2 -P 4 -t 5
  # 期望：5GbE 约 4.6–4.7 Gbps（~580 MB/s）
  ```
- **常见报错与排查**：
  - **执行 `netplan apply` 时当前 SSH 断开**：若是通过旧网卡名连入，改名瞬间会断线，属正常现象；等 5 秒用新 IP 重连即可。
  - **协商速率掉到 `100Mb/s` 或 `1000Mb/s`**：检查网线（建议超六类 Cat6A）、水晶头，并在 Windows 网卡高级属性关闭 `EEE（节能以太网）` 与 `WolShutdownLinkSpeed`。
  - **能 ping 通但大文件/模型推理卡死**：检查两端 MTU 是否一致（必须同为 `1500` 或同为 `9000`）。

---

## 第 3 步：配置免密 SSH 与 Windows 快捷别名（远程调试核心）

- **在做什么**：让 Windows 主机的自动化脚本（`serve-qwen-dual.py`、`serve-maya-dual.py`、`maya-sync.py`）和本地 AI 助手能够零交互、免密执行从机命令。
- **在 Windows PowerShell 执行**：
  ```powershell
  # 1) 生成专用 Ed25519 密钥（无密码短语）
  ssh-keygen -t ed25519 -N "" -f "$HOME\.ssh\id_ed25519_ai_worker"

  # 2) 上传公钥到 Linux 从机（首次需输入 Linux 登录密码）
  type "$HOME\.ssh\id_ed25519_ai_worker.pub" | ssh <USER>@10.77.0.2 "mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"

  # 3) 可选：写入 Windows ~/.ssh/config，以后直接 `ssh worker3060`
  @"
  Host worker3060
      HostName 10.77.0.2
      User <USER>
      IdentityFile ~/.ssh/id_ed25519_ai_worker
      IdentitiesOnly yes
      ServerAliveInterval 15
      ServerAliveCountMax 3
  "@ | Add-Content "$HOME\.ssh\config"
  ```
- **验收信号**：
  ```powershell
  ssh -i "$HOME\.ssh\id_ed25519_ai_worker" -o BatchMode=yes <USER>@10.77.0.2 "hostname && echo SSH_OK"
  # 期望：不弹密码，直接打印主机名与 SSH_OK
  ```
- **常见报错与排查（AI 助手高频避坑）**：
  1. **`REMOTE HOST IDENTIFICATION HAS CHANGED`**：重装系统后旧主机指纹冲突，执行 `ssh-keygen -R 10.77.0.2` 和 `ssh-keygen -R <WORKER_LAN_IP>` 即可。
  2. **Windows PowerShell 5.1 调 `ssh` 传复杂 Bash 命令时引号被剥离或带入 `\r\n`**：
     - PowerShell 调原生 `ssh.exe` 会把内层双引号剥掉；Python `subprocess` 开 `text=True` 在 Windows 上会往 stdin 写 `\r\n`，导致 Linux `bash` 报 `set: -: invalid option`。
     - **标准解法**：把多行脚本用 UTF-8 纯 `\n` 字节流喂给 `bash -s`（`input=script.encode('utf-8')`），或先 `scp` 到 `/tmp/run.sh` 再执行。
  3. **忘记关闭旧进程导致切换模型 OOM**：
     ```powershell
     ssh -i "$HOME\.ssh\id_ed25519_ai_worker" <USER>@10.77.0.2 "pkill -9 -f 'strata|maya-ds4' 2>/dev/null || true; sleep 1; nvidia-smi --query-gpu=memory.used,memory.free --format=csv,noheader"
     ```

---

## 第 4 步：安装 NVIDIA 驱动、CUDA 13 Toolkit 与 `gpu-unlock`

- **在做什么**：安装支持 CUDA 13 的 NVIDIA 闭源/开源内核驱动、CUDA Toolkit 13.x（供本机编译 `strata` 和 `maya-ds4` 的 `sm_86` 核函数），以及 `gpu-unlock` 并配置开机自动生效。
- **第 4.1 步：安装 NVIDIA 驱动与 CUDA 13**：
  ```bash
  # 安装推荐驱动（或按 NVIDIA 官方 CUDA 13 repo 安装 cuda-toolkit-13-x）
  sudo apt install -y ubuntu-drivers-common
  sudo ubuntu-drivers autoinstall
  # 安装完重启一次
  sudo reboot
  ```
  重启后验证驱动与 `nvcc`：
  ```bash
  nvidia-smi
  /usr/local/cuda/bin/nvcc --version
  ```
- **第 4.2 步：安装 `gpu-unlock`（开机自启）**：
  - 按上游项目 [zagitta/gpu-unlock](https://github.com/zagitta/gpu-unlock) 的说明在 Linux 从机编译安装并启用开机自动加载（kernel module / systemd service）。
  - 重启验证是否全自动生效（无需每次开机手动执行）：
    ```bash
    lsmod | grep -i unlock || dmesg | grep -i unlock | tail -n 5
    nvidia-smi --query-gpu=name,driver_version,power.limit,memory.total,memory.free --format=csv
    ```
- **第 4.3 步：Ubuntu 25.x / 26.x 编译 CUDA 13 时的 GCC 15/13 混编避坑（重要！）**：
  - 安装 `g++-13` 作为 `nvcc` 的 host compiler：
    ```bash
    sudo apt install -y gcc-13 g++-13
    ```
  - CMake 配置时务必传 `-DCMAKE_CUDA_HOST_COMPILER=/usr/bin/g++-13`。
  - 如果系统默认 `/usr/bin/c++` 是 `g++-15`，链接阶段可能会报：
    `undefined reference to '__cxa_call_terminate'`（原因是 `nvcc` 注入了 `-L/usr/lib/gcc/x86_64-linux-gnu/13` 覆盖了系统的 GCC 15 `libstdc++`）。
  - **修复**：在 CMake 中追加：
    ```cmake
    add_link_options(-L/usr/lib/gcc/x86_64-linux-gnu/15 -L/usr/lib/x86_64-linux-gnu)
    ```

---

## 第 5 步：开机一键巡检脚本（从 Windows 主机验证从机状态）

每次从机开机后，在 Windows 主机跑这一条命令，3 秒验收显存、内存、`gpu-unlock`、硬盘空间和端口占用：

```powershell
ssh -i "$HOME\.ssh\id_ed25519_ai_worker" -o BatchMode=yes <USER>@10.77.0.2 '
echo "=== 1. GPU & VRAM ==="
nvidia-smi --query-gpu=name,driver_version,memory.used,memory.free,power.limit --format=csv
echo "=== 2. GPU_UNLOCK ==="
lsmod | grep -i unlock || echo "(check dmesg / service)"
echo "=== 3. COMPUTE APPS ==="
nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv
echo "=== 4. RAM & DISK ==="
free -h
df -h / /home
echo "=== 5. LISTENING PORTS ==="
ss -tlnp | grep -E "8080|8081|18746|55009" || echo "no inference ports listening"
'
```

- **验收信号**：
  - `memory.used` 约 `1 MiB`，`memory.free` 约 `11,900+ MiB`；
  - `COMPUTE APPS` 为空；
  - `/home` 剩余空间满足要同步的模型大小（Qwen3.8 需 ~120 GB，DeepSeek-V4.1-Flash 需 ~250 GB，Qwen4 单机需 ~40 GB）。
- **安全关机命令**：
  ```powershell
  ssh -i "$HOME\.ssh\id_ed25519_ai_worker" <USER>@10.77.0.2 "sudo poweroff"
  ```

---

## 第 6 步：多模式总启动台设计思路（附直接喂给本地 AI 助手的生成指令）

当你同时在这套 `Windows 主机 + Linux 从机` 上维护多种推理模式（例如：双机 DeepSeek-V4.1-Flash-1214、双机 Qwen3.8 + Vision、从机单机 Qwen4）时，**90% 的报错（OOM、`Address already in use`）都来自切换模式时忘了停掉上一个引擎或 `:8081` 网桥**。

因为每个人的盘符、内网 IP、SSH 用户名和模型目录都不同，不建议硬套别人写死路径的脚本，而是按下面 **3 条原则** 写一个自己本机专用的交互式总启动台（Python + `.cmd`）：

1. **任何启动动作前，先执行统一的 `stop_all()`**：
   - Windows 主机侧：停止 `serve-maya-dual.py` / `serve-qwen-dual.py` / `monitor.py` / `strata.exe` / `strata_bridge.exe` / `maya-ds4.exe` 以及 `:8081` 局域网转发任务；
   - Linux 从机侧：通过 SSH 一键清理 `tmux` 单机服务与残留的 `strata` / `strata_bridge` / `maya-ds4` / `strata-poly` 进程，等待 2 秒确认从机显存回到 `~1 MiB`。
2. **按编号拉起目标模式（独立窗口运行，互不干扰）**：
   - `[1]` 双机 DeepSeek-1214（Project Maya，`:8080` WebUI + 内置 `:8081` 网桥）；
   - `[2]` 双机 Qwen3.8 + Vision（Strata-Tunnel，`:8080` + `:8081` 转发 + `:8765` 双机网页监控）；
   - `[3]` 从机单机 Qwen4（SSH 拉起 `tmux` 后台常驻 + 轮询从机 `:8081/capabilities` 直到 `ready=true`）；
   - `[0]` 一键全部停机；`[5]` 状态巡检；`[9]` 停机并安全关机 Linux 从机（需输入 `yes` 二次确认）。
3. **巡检面板（`status`）统一只读 4 个信号**：
   - 主机与从机的 `nvidia-smi`（显存已用/空闲/温度）；
   - 主机 `:8081/capabilities`（或 `:8080/v1/models`）；
   - 双机网页监控 `:8765/api/cluster`；
   - 从机单机服务 `<WORKER_LAN_IP>:8081/capabilities`。

### 直接复制给你的本地 AI 助手的生成指令

> 请根据我当前电脑上的实际目录、内网 IP、SSH 私钥路径和模型配置文件，在我本机（不提交到 Git 仓库）生成一个交互式总启动台 `Start-AI-Hub.cmd` + `ai_hub.py`：
> 1. 启动任何模式前自动先执行 `stop_all()`，彻底停掉 Windows 主机与 Linux 从机上的旧推理进程、监控和 `:8081` 网桥，防止显存 OOM 或端口冲突；
> 2. 菜单提供：`[1]` 双机 Project Maya（DeepSeek-V4.1-Flash-1214）、`[2]` 双机 Strata-Tunnel（Qwen3.8 + Vision + `:8081` 转发 + `:8765` 监控）、`[3]` Linux 从机单机 Qwen4（`tmux` 后台）、`[5]` 双机显存与端口实时巡检、`[0]` 一键全部停机、`[9]` 二次确认后关机 Linux 从机；
> 3. 写完后自动运行一次 `ai_hub.py status` 验收输出，确认不打断我当前正在运行的服务。

