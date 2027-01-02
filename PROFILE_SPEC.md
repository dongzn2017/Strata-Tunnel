# profile.toml 契约规范

`profile.toml` 是运行配置的**唯一事实源**。

- StrataTunnel 负责：探测、推荐、带校验下载、用 `agent/plan.py --write-profile` 写**初版** profile，并提供无状态的前台启动脚本。
- 中控（如 Cockpit）或你自己负责：tmux、停止、显存回收、监控、建隧道，以及之后的所有调参。
- 调参只改 `profile.toml`。中控或本地加载器 `agent/profiles.py` 读取它，把值作为环境变量注入启动脚本。

示例：[单模型](recipes/maya-v1.2.48-ds4/dual_ds4.profile.example.toml)（两台机器拼一个模型）、
[双 Agent](examples/dual-agent.profile.toml)（两个端点）。

## 字段

标 **新增** 的字段是在原 Cockpit 草案之上增加的，中控需要相应支持。

| 位置 | 字段 | 含义 |
| --- | --- | --- |
| `[settings]` | `port_wait_timeout_s`、`vram_safe_mib` | 中控自用；本仓库只写初值 |
| `[profiles.X]` | `desc` | 说明 |
| | `mode` | `single-model`（1 个端点，单卡或双机拼一个模型）或 `dual-agent`（2 个端点，最多 2 个 Agent） |
| | `kill_sessions_front` / `_back` | 中控切换前要停的会话；初版只列本 profile 自己的会话 |
| `[[profiles.X.steps]]` | `host` | 在哪台机器执行；`local` 为本机 |
| | `session` | 会话名 |
| | `cmd` | 前台启动命令 |
| | `wait_port` | 就绪前要等的端口 |
| | `role` **新增** | 本步骤使用哪个端点的参数 |
| `[profiles.X.steps.env]` **新增** | 任意 `KEY = "字符串"` | 路径、绑定地址、密钥文件路径和调优旋钮 |
| `[[profiles.X.endpoints]]` | `role` | `primary` 或 `subagent` |
| | `model_id` | `/v1/models` 应返回的名字 |
| | `base_url` | 客户端访问地址，必须带端口 |
| | `context` | 上下文长度，≥65536 |
| | `output` | 缺省最大输出（即 max_output），≥16384，且 `< context` |
| | `thinking_budget` **新增（可选）** | 可选整数，省略或 `0` = 不限制（自由思考）；仅 `> 0` 时由支持原生硬截断的引擎生效（当前仅 Project Maya 全系，基准默认 `4096`，且须 `≤ output`） |
| | `reasoning_effort` **新增（可选）** | 可选字符串（`"none"` / `"low"` / `"medium"` / `"high"`）或整数 `1..100`，默认省略 |
| | `vision` | 是否读图 |
| `[[profiles.X.tunnels]]` | `host`、`remote`、`local` | 可选；由中控或用户建立 SSH 隧道 |

各引擎通用的 `env` 键：

| 键 | 缺省 | 含义 |
| --- | --- | --- |
| `ST_REPO` | 无 | 仓库在该机器上的路径，供 `cmd` 引用 |
| `BIND_HOST` | `127.0.0.1` | 服务绑定地址 |
| `API_KEY_FILE` | 无 | 密钥**文件**的绝对路径（不展开 `~`）；密钥本身不写进 profile |

## 注入规则

执行第 N 步时，环境变量 = 当前环境 + 该步的 `env` 表 + 下面这些派生值：

| 变量 | 来源 |
| --- | --- |
| `ST_MODEL_ID` | 端点 `model_id` |
| `ST_CONTEXT` | 端点 `context` |
| `ST_MAX_OUTPUT` | 端点 `output` |
| `ST_THINKING_BUDGET` | 端点 `thinking_budget`（仅在端点设置该字段时注入；省略时不注入） |
| `ST_REASONING_EFFORT` | 端点 `reasoning_effort`（仅在端点设置该字段时注入；省略时不注入） |
| `ST_VISION` | 端点 `vision`（`on` / `off`） |
| `ST_PORT` | 该步的 `wait_port` |

- 上表的变量不能写在 `env` 里；要改就改端点字段。
- 启动脚本只用 `${变量:-缺省}` 读取，**不得覆盖注入值**；渲染出的 JSON 配置也以注入值为准，示例 JSON 只是模板。
- 优先级：profile 注入的 `ST_*` > 引擎前缀变量（`BASALT_CONTEXT`、`STRATA_CONTEXT`、`LLAMA_CONTEXT`、
  `MAYA_MAX_CONTEXT` 等，用于不带 profile 的手动启动，见各配方的 `config.example.env`）> 脚本缺省。
- 不要在 `cmd` 里 `source` 一个会改写这些变量的文件。

## 网络访问

下面两种都是正式支持的方式。不写 `BIND_HOST` 就是只在本机回环。

### A. 回环（缺省）

本机客户端直接用 `http://127.0.0.1:端口`。另一台机器经 SSH 隧道访问，profile 里用 `[[profiles.X.tunnels]]` 记录：
`ssh -N -L 127.0.0.1:8081:127.0.0.1:8081 <节点>`。

### B. 局域网直连

`agent/plan.py --lan --write-profile profile.toml` 直接生成。手改时是三处：

1. 服务步骤的 `env`：`BIND_HOST = "0.0.0.0"`，`API_KEY_FILE = "/绝对路径/api.key"`。
2. 端点的 `base_url` 改成 `http://<节点 IP>:端口`。
3. 删掉对应的 `[[profiles.X.tunnels]]`。

在提供服务的机器上建密钥文件，并用防火墙只放行客户端（先放行 SSH，再启用防火墙）：

```bash
mkdir -p ~/.config/strata-tunnel
(umask 077; openssl rand -hex 24 > ~/.config/strata-tunnel/api.key)
sudo ufw allow from <客户端 IP> to any port 8080 proto tcp
sudo ufw deny 8080/tcp
```

中控和客户端直连 `base_url`，带 `Authorization: Bearer <密钥>`。没有密钥时启动脚本拒绝绑定非回环地址。
传输是明文 HTTP，只在可信局域网里用。

| 引擎 | 密钥怎样交给服务端（都不出现在进程列表里） |
| --- | --- |
| Maya v1.2.48 | 环境变量 `MAYA_API_KEY`，可从 `API_KEY_FILE` 读入 |
| Basalt | `--api-key-file` |
| Strata / PolyStrata | 环境变量 `STRATA_API_KEY`，同上 |
| llama.cpp | 环境变量 `LLAMA_API_KEY`，同上 |
| MayaEngine v2.0.4 | 启动脚本写入权限 0600 的私有配置文件；绑定 `0.0.0.0` 时只接受非浏览器请求 |

双机链路端口（DS4 的 19090、llama.cpp RPC 的 50052）没有认证，也不受 `BIND_HOST` 控制：用 `MAYA_POOL_BIND` /
`RPC_BIND` 绑定链路地址，并用防火墙限定为只放行另一台机器。

## 加载器

```bash
python3 agent/profiles.py check  profile.toml            # 校验字段、下限、占位符
python3 agent/profiles.py env    profile.toml --step 0   # 打印该步的 export，用于安装/编译脚本
python3 agent/profiles.py exec   profile.toml --step 0   # 在当前终端前台运行该步
python3 agent/profiles.py verify profile.toml            # 用 /v1/models 核对端点
```

`exec` 只在本机执行，不做 SSH；后端步骤请在后端机器上运行。`verify` 的密钥依次取自环境变量
（`ST_API_KEY` 等）、`API_KEY_FILE`、该端点步骤的 `API_KEY_FILE`。需要 Python 3.11+，或 3.10 加 `tomli`。

## 思考截断策略（仅 Maya 原生，不写 MCP / 代理）

- **仅对 Project Maya 全系（`maya-ds4` v1.2.48 与 `mayaengine` v2.0.4）启用原生思考硬截断**：DS4 等深度 RL 模型写代码容易过度思考内耗，基准默认 `thinking_budget = 4096`（设 `0` 或省略可放开为自由思考）。
- **Basalt / Strata / PolyStrata / `llama.cpp` 严禁截断，保持自由思考**：这类模型思考轻快，需要完整思考保障质量；`plan.py` 不会为它们写入 `thinking_budget`，启动脚本也不注入任何思考截断参数。
- **不引入外部 MCP 或 SSE 拦截代理**：全部仅复用引擎原生配置与请求体参数。

## 真值以 `/v1/models` 为准

`model_id`、实际上下文和多模态能力以运行中的服务为准，与 profile 不符时中控应显示 **Mismatch**。
`output`、`thinking_budget`、`reasoning_effort` 和调优旋钮只存在于 profile。

| 引擎 | id | 上下文（`meta.n_ctx`） | 模态 |
| --- | --- | --- | --- |
| Basalt、Strata、PolyStrata、llama.cpp、Maya v1.2.48 | 有 | 有 | 有 |
| MayaEngine v2.0.4 | 有 | **没有** | **没有** |

拿不到的字段标 **Unverified**，不能当作通过。

## 各引擎怎么落实下限

| 引擎 | `context` | `output`（缺省最大输出） | `thinking_budget` / `reasoning_effort` |
| --- | --- | --- | --- |
| Maya v1.2.48 | 启动参数 | `*.shared-settings.json` | 渲染进 `ds4_front.json`（默认 `4096`，`0` 显式放开）；`reasoning_effort` 校验后按 number/string 写入 |
| MayaEngine v2.0.4 | `--max-context` | **无法在服务端设置**：缺省 256，客户端必须传 `max_tokens`（≥16384） | `thinking_budget` 写入 `server_settings.json`（默认 `4096`，`0` 放开）；`reasoning_effort` 仅按请求体传入 |
| Basalt | `--max-context` | 服务端无缺省上限：不传 `max_tokens` 时用剩余上下文 | **不截断（自由思考）**：省略 `thinking_budget`，不注入 `--reasoning-budget-tokens` |
| Strata / PolyStrata | 改写运行配置里的 `--max-context` / `--ctx` | `*.shared-settings.json` | **不截断（自由思考）**：省略 `thinking_budget`，不写入 `reasoning_budget_tokens` |
| llama.cpp | `-c`（`-np 1`） | `-n` | **不截断（自由思考）**：省略 `thinking_budget`，不注入 `--reasoning-budget` |
