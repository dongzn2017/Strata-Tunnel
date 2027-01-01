# Strata-Tunnel

<p align="center">
  <img src="assets/strata-tunnel-logo.png" alt="Strata-Tunnel" width="180" />
</p>

**面向消费级单机 / 双机的本地大模型部署配方库，也是一份本地 AI 读得懂、照着能复现的部署 Skill。**
覆盖目标是三大主力引擎：Project Maya、Basalt、Strata。

*A small library of local-LLM deployment recipes for consumer PCs (one or two), written so that a
local AI agent can reproduce them. Engines: Project Maya, Basalt, Strata.*

## 这里有什么，没有什么

| 本仓库提供 | 交给外部工具（如 Cockpit） |
| --- | --- |
| 硬件预检 | 多机调度与模型切换 |
| 前台 `exec` 启动脚本 | `tmux` 后台托管、开机自启 |
| 固定版本与校验值的配方 | 监控界面 |
| 排错表和给 AI 的操作步骤 | 会话清理与显存回收 |

## 配方

| 配方 | 引擎 | 拓扑 | 状态 |
| --- | --- | --- | --- |
| [maya-v1.2.48-ds4](recipes/maya-v1.2.48-ds4/README.md) | Project Maya v1.2.48 | 双机 12 GB + 12 GB 显存，64 GB + 32 GB 内存 | 首个主力配方 |
| — | Basalt | 单卡 / 双卡 | 规划中 |
| — | Strata | 单机 / 双机 | 规划中 |

首个配方跑的是 DeepSeek-V4.1-Flash-1214（Maya-XS 量化）：128K 上下文、16K 输出、DSpark 草稿。
**纯文本**：该版本引擎的跨机链路不传图片。需要两台 Linux x86-64 电脑、每台约 285 GB NVMe 空间。

新增配方的约定见 [recipes/README.md](recipes/README.md)。

## 怎么用

**让本地 AI 来做**：克隆仓库，对你的 AI 助手说：

> 请阅读 AGENT_DEPLOY.md，按步骤帮我部署。下载、安装和启停服务前先问我。

**自己动手**：按 [AGENT_DEPLOY.md](AGENT_DEPLOY.md) 的步骤执行，人照着做同样可以。

```bash
git clone https://github.com/dongzn2017/Strata-Tunnel.git
cd Strata-Tunnel/recipes/maya-v1.2.48-ds4
cp config.example.env config.env      # 每台机器各改一份
set -a; . ./config.env; set +a
./scripts/preflight.sh front          # 另一台用 back；只读检查
```

## 安全默认

- 服务默认只监听 `127.0.0.1`。监听局域网必须设置 `MAYA_API_KEY`，否则拒绝启动。
- 双机链路端口 19090 没有认证和加密，必须用防火墙限定为只放行前端节点。
- 下载的权重逐个校验 SHA-256，引擎固定到 commit。

规则示例见[配方的网络与安全一节](recipes/maya-v1.2.48-ds4/README.md#network-and-security)。

## 目录

```text
Strata-Tunnel/
├── AGENT_DEPLOY.md          给本地 AI 的逐步部署指南
├── AGENTS.md                指向 AGENT_DEPLOY.md
├── recipes/                 维护中的配方
├── experimental/            不再维护的实验（MayaEngine v2.0.0 TCP 补丁）
├── licenses/                历史版本涉及的第三方许可证
└── tests/                   静态检查
```

## 历史

项目最早是 Strata / Project Maya 的跨机推理隧道（C++ 共享内存桥接、针对锁定版本 Strata 的补丁、
Windows 与 Linux 混合启动脚本）。那套代码保留在
[`v1.0.0` 标签](https://github.com/dongzn2017/Strata-Tunnel/tree/v1.0.0)，不再维护，也不在当前分支里。
v2.0.0 的引擎选型工具同样已移除，见提交历史。

## 自检

```bash
python -m unittest discover -s tests -v
```

只做静态检查，不连接任何机器。需要 Python 3.11+。

## 许可证

本仓库原创内容为 [MIT](LICENSE)。引擎和模型权重不在本仓库分发，各有自己的许可证。
`experimental/maya-v2-tcp/` 中的补丁见[该目录的归属声明](experimental/maya-v2-tcp/README.md#licences-and-attribution)。
