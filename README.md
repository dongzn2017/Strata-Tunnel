# Strata-Tunnel

<p align="center">
  <img src="assets/strata-tunnel-logo.png" alt="Strata-Tunnel" width="180" />
</p>

**面向消费级单机 / 双机、覆盖 Basalt、Strata / PolyStrata、Project Maya 三大引擎的轻量部署配方库，
本质上是一份写给本地 AI 看的确定性复现 Skill。**

*Deployment recipes for local LLMs on one or two consumer PCs (Basalt, Strata / PolyStrata, Project
Maya), written so that a local AI agent can reproduce them.*

## 流程

```mermaid
flowchart LR
  A[探测硬件<br/>probe.py] --> B[推荐引擎与模型<br/>plan.py]
  B --> C[写 profile.toml]
  C --> D[带校验下载<br/>stage.py]
  D --> E[前台启动<br/>profiles.py exec]
  E --> F[核对 /v1/models<br/>profiles.py verify]
```

让本地 AI 来做：克隆仓库后对它说“请阅读 AGENT_DEPLOY.md，按步骤帮我部署。下载、安装和启停服务前先问我。”
自己动手也照同一份 [AGENT_DEPLOY.md](AGENT_DEPLOY.md)。

```bash
git clone https://github.com/dongzn2017/Strata-Tunnel.git
cd Strata-Tunnel
python3 agent/probe.py --out .sidecar/front.json          # 只读
python3 agent/plan.py --probe .sidecar/front.json         # 只给建议，不下载不启动
```

## 引擎 × 拓扑 × 模型

| 引擎 | 拓扑 | 固定版本 | 模型 | 思考策略 | 配方 |
| --- | --- | --- | --- | --- | --- |
| Basalt | 单机，主卡须为 Blackwell（12 GB+） | v0.12.0 | Qwen4-35B-A3B、Mistral 5 Nano、Hy4.1-Flash | 自由思考（不截断） | [basalt](recipes/basalt/README.md) |
| PolyStrata | 单机 | v0.2.20-poly.20 | Qwen4-35B-A3B（含 3060 子 Agent） | 自由思考（不截断） | [strata](recipes/strata/README.md) |
| Strata | 单机 | v0.2.49 | Mistral 5 Nano、Muse-Glimmer-1.5-30B | 自由思考（不截断） | [strata](recipes/strata/README.md) |
| MayaEngine | 单机（源码构建，多卡仅单机 TP） | v2.0.4 | Mistral 5 Nano、Hy4.1-Flash | 原生硬截断（默认 4K） | [maya-v2-single](recipes/maya-v2-single/README.md) |
| Project Maya | 双机原生 TCP（锁定双机态） | v1.2.48（锁定） | 仅 DeepSeek-V4.1-Flash-1214（Maya-XS） | 原生硬截断（默认 4K） | [maya-v1.2.48-ds4](recipes/maya-v1.2.48-ds4/README.md) |
| llama.cpp RPC | 双机 RPC（锁定双机态） | b13800（锁定） | 仅 Muse-Glimmer-1.5-30B | 自由思考（不截断） | [rpc-llamacpp](recipes/strata/rpc-llamacpp/README.md) |

当前仓库仅保留**两个双机拼模型方案**（Project Maya `v1.2.48` 跑 DS4、上游 llama.cpp `b13800` RPC 跑 Muse），其余全部聚焦单机最新稳定版；MayaEngine `v2.0.4` 多卡均为单机多卡（TP），不含跨主机 TCP 拆层。

另支持**双 Agent**：两台机器各跑一个模型、两个端口，最多 2 个（例如主机 Mistral 主 Agent + 3060 上的
Qwen4 子 Agent）。

### 验证程度

| 状态 | 范围（目录里的 `tested` 字段） |
| --- | --- |
| 维护者在本机运行过该引擎版本和模型 `maintainer` | Basalt v0.12.0：Qwen4、Mistral 5 Nano、Hy4.1（STQ） |
| 本项目早期版本有真机记录 `history` | DS4 双机；PolyStrata Qwen4（3060） |
| 只对照上游源码和文档，**没有真机运行过** `none` | 其余组合 |

整理后的启动脚本本身都还没有在真机上跑过。配方 README 里的 `TODO(verify-on-host)` 标出仍待实机确认的部分。

## 统一底线

上下文 ≥64K（内存充裕时 128K / 256K）、最大输出 ≥16K；思考截断**仅对 Project Maya 全系启用原生硬截断**（基准默认 4K，不引入外部 MCP 或 SSE 拦截代理），**Basalt / Strata / PolyStrata / llama.cpp 保持自由思考、严禁截断**。首次启动用保守参数，跑通后再按各配方的调优手册逐项加码。视觉默认关闭。

## profile.toml

运行配置只有这一个来源。本仓库写初版并提供无状态前台脚本；tmux、停止、显存回收、监控和调参交给中控（如
Cockpit）或你自己。字段、注入规则和真值校验见 [PROFILE_SPEC.md](PROFILE_SPEC.md)；示例：
[单模型](recipes/maya-v1.2.48-ds4/dual_ds4.profile.example.toml)、[双 Agent](examples/dual-agent.profile.toml)。

## 安全默认

- 服务默认只监听 `127.0.0.1`。局域网直连是正式支持的选项：`BIND_HOST=0.0.0.0` 加密钥文件和防火墙
  （`plan.py --lan`，见 [PROFILE_SPEC.md](PROFILE_SPEC.md#网络访问)）；没有密钥拒绝启动。
- 双机链路（Maya 的 19090、llama.cpp RPC 的 50052）没有认证和加密，必须用防火墙限定为只放行前端机器。
- 引擎固定到版本和 commit；本仓库下载的文件逐个校验 SHA-256，Strata / PolyStrata 的权重由其上游安装器校验。

## 目录

```text
Strata-Tunnel/
├── AGENT_DEPLOY.md     给本地 AI 的逐步部署指南（Skill 入口）
├── PROFILE_SPEC.md     profile.toml 契约
├── agent/              probe / plan / stage / profiles，只用标准库
├── catalog/            引擎版本、模型、权重校验值和内存门槛
├── recipes/            各引擎配方
├── examples/           profile 示例
├── experimental/       不用于生产的实验存档（MayaEngine v2.0.0 TCP 补丁）
├── licenses/           历史版本涉及的第三方许可证
└── tests/              静态检查和决策逻辑测试
```

## 历史

项目最早是 Strata / Project Maya 的跨机推理隧道（C++ 共享内存桥接、针对锁定版本 Strata 的补丁、Windows 与
Linux 混合启动脚本）。那套代码保留在
[`v1.0.0` 标签](https://github.com/dongzn2017/Strata-Tunnel/tree/v1.0.0)，不再维护。
此后版本里的进程托管、切换和监控工具不在当前分支；探测、规划和校验下载按现在的矩阵重写。

## 自检

```bash
python -m unittest discover -s tests -v
```

不连接任何机器。测试需要 Python 3.11+；`agent/profiles.py` 在 3.10 上需要 `tomli`。

## 许可证

本仓库原创内容为 [MIT](LICENSE)。引擎和模型权重不在本仓库分发，各有自己的许可证。
`experimental/maya-v2-tcp/` 中的补丁见[该目录的归属声明](experimental/maya-v2-tcp/README.md#licences-and-attribution)。
