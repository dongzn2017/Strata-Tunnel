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
| `[profiles.X.steps.env]` **新增** | 任意 `KEY = "字符串"` | 路径、绑定地址和调优旋钮 |
| `[[profiles.X.endpoints]]` | `role` | `primary` 或 `subagent` |
| | `model_id` | `/v1/models` 应返回的名字 |
| | `base_url` | 客户端访问地址，必须带端口 |
| | `context` | 上下文长度，≥65536 |
| | `output` | 缺省最大输出（即 max_output），≥16384 |
| | `thinking_budget` **新增** | 思考预算，≥4096，且 ≤ `output` |
| | `vision` | 是否读图 |
| `[[profiles.X.tunnels]]` | `host`、`remote`、`local` | 可选；由中控或用户建立 SSH 隧道 |

## 注入规则

执行第 N 步时，环境变量 = 当前环境 + 该步的 `env` 表 + 下面这些派生值：

| 变量 | 来源 |
| --- | --- |
| `ST_MODEL_ID` | 端点 `model_id` |
| `ST_CONTEXT` | 端点 `context` |
| `ST_MAX_OUTPUT` | 端点 `output` |
| `ST_THINKING_BUDGET` | 端点 `thinking_budget` |
| `ST_VISION` | 端点 `vision`（`on` / `off`） |
| `ST_PORT` | 该步的 `wait_port` |

- 上表的 `ST_*` 不能写在 `env` 里；要改就改端点字段。
- 启动脚本只用 `${变量:-缺省}` 读取，**不得覆盖注入值**；渲染出的 JSON 配置也以注入值为准，示例 JSON 只是模板。
- 不要在 `cmd` 里 `source` 一个会改写这些变量的文件。
- `ST_HOST`（写在 `env` 里）决定绑定地址，缺省 `127.0.0.1`。非回环地址必须带密钥：
  `MAYA_API_KEY`（DS4）、`STRATA_API_KEY`、`LLAMA_API_KEY` 从环境读取；Basalt 用 `ST_API_KEY_FILE`。
  **密钥不要写进 profile**，在启动它的 shell 里设置。
- `ST_REPO` 是仓库在该机器上的路径，供 `cmd` 引用。

## 加载器

```bash
python3 agent/profiles.py check  profile.toml            # 校验字段、下限、占位符
python3 agent/profiles.py env    profile.toml --step 0   # 打印该步的 export，用于安装/编译脚本
python3 agent/profiles.py exec   profile.toml --step 0   # 在当前终端前台运行该步
python3 agent/profiles.py verify profile.toml            # 用 /v1/models 核对端点
```

`exec` 只在本机执行，不做 SSH；后端步骤请在后端机器上运行。需要 Python 3.11+，或 3.10 加 `tomli`。

## 真值以 `/v1/models` 为准

`model_id`、实际上下文和多模态能力以运行中的服务为准，与 profile 不符时中控应显示 **Mismatch**。
`output`、`thinking_budget` 和调优旋钮只存在于 profile。

| 引擎 | id | 上下文（`meta.n_ctx`） | 模态 |
| --- | --- | --- | --- |
| Basalt、Strata、PolyStrata、llama.cpp、Maya v1.2.48 | 有 | 有 | 有 |
| MayaEngine v2.0.0 | 有 | **没有** | **没有** |

拿不到的字段标 **Unverified**，不能当作通过。

## 各引擎怎么落实下限

| 引擎 | `context` | `output`（缺省最大输出） | `thinking_budget` |
| --- | --- | --- | --- |
| Maya v1.2.48 | 启动参数 | `*.shared-settings.json` | 渲染进配置 |
| Basalt | `--max-context` | 服务端无缺省上限：不传 `max_tokens` 时用剩余上下文 | `--reasoning-budget-tokens` |
| Strata / PolyStrata | 改写运行配置里的 `--max-context` / `--ctx` | `*.shared-settings.json` | 配置键 |
| llama.cpp | `-c`（`-np 1`） | `-n` | `--reasoning-budget` |
| MayaEngine v2.0.0 | `--max-context` | **无法在服务端设置**：缺省 256，客户端必须传 `max_tokens` | `server_settings.json` |
