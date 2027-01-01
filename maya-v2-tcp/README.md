# MayaEngine v2.0.0 TCP Stage Split (Phase 2.5)

基于官方 `mw00/MayaEngine` **`v2.0.0`**（commit `472f6512d9a1`）的跨机异构双卡 TCP 拆层补丁与参数化启动脚本，针对 **GLM-5.3-Flash Maya-S24**（`IQ2_XXS_S`，~94.7 GB）在 **RTX 5070 (12GB+64GB) + RTX 3060 (12GB+32GB, 5GbE)** 上的实测优化定版。

## 目录结构

```text
maya-v2-tcp/
├── patches/
│   └── maya-v2.0.0-tcp-phase2.5.patch   # 完整统一补丁：maya-core (16) + maya_app (2) = 18 files (150 KB)
├── scripts/
│   ├── build_maya_tcp.sh                # 一键拉取 v2.0.0、打补丁并编译 maya-core
│   ├── run_back.sh                      # Back 无头 Worker 启动脚本 (默认 3060: 30:46)
│   └── run_front_serve.sh               # Front HTTP :8080 启动脚本 (maya_app serve 封装)
├── cockpit/
│   └── dual_glm53.profile.example.toml  # 脱敏可复用 Cockpit profile 模板
└── README.md
```

## 核心特性（Phase 2.5）

- **P0 — GPU DMA 分组 Prefill + 1-in-flight Chunk 流水线**：4K Prefill `315–328 tok/s`、16K Prefill `312 tok/s`（相对 Phase 1 24.85 tok/s 提升 >12×）。
- **P1 — KDA Prefix Cache 快照同步**：双端同步 `rp_take / seq_restore / rp_free`，32/32 回退一致。
- **P2 — 零额外 RTT 内置 MTP (`blk.45`)**：贪婪模式 `--repeatable` 下 128/128 比特级无损一致。
- **P2.5 — 小 batch GPU DMA & 草稿深度可调**：
  - `MAYA_GLM53_DMA_MIN_T=2`（默认 17 不影响原版）允许 `T=2..4` 验证步走 GPU DMA。
  - `MAYA_MTP_MAX_DRAFT=1`（D=1）在 `0:30 + 30:46` 切点下实现 `disk=0.0 MiB`、`Swap=+0`、`4K Decode 18.31 tok/s`。

## 快速构建与启动

### 1. 编译（Linux CUDA）

```bash
# 5070 (sm_120)
CUDA_ARCH=120 BUILD_DIR=build-sm120 ./scripts/build_maya_tcp.sh

# 3060 (sm_86)
CUDA_ARCH=86  BUILD_DIR=build-sm86  ./scripts/build_maya_tcp.sh
```

### 2. 启动顺序（先 Back，再 Front）

```bash
# Back (3060)
MAYA_TCP_LISTEN=10.77.0.2:19090 MAYA_STAGE_RANGE=30:46 ./scripts/run_back.sh

# Front (5070) — 通过 maya_app serve 暴露 OpenAI 兼容 HTTP :8080
MAYA_TCP_PEER=10.77.0.2:19090 MAYA_STAGE_RANGE=0:30 ./scripts/run_front_serve.sh
```

> 说明：`maya-core --serve` 本身只走 stdin/stdout 协议，必须由 `run_front_serve.sh` 通过 `python3 -m maya_app --data-dir <isolated_dir> serve --allow-dev-binary` 封装为 HTTP `:8080` 才可被 OpenAI 客户端与 Cockpit 访问。

## 5070 + 3060 实测数据（5GbE, 0 Swap, 0 SSD 换页）

| 指标 | Phase 1 优化后 | Phase 2.5 最终实测 |
| :--- | ---: | ---: |
| 4K Prefill | 24.85 tok/s | **315–328 tok/s** |
| 16K Prefill | — | **312 tok/s** |
| 4K Decode (`--drafting off`, `0:29+29:46`) | 11.69 tok/s | 11.69 tok/s |
| 4K Decode (`MTP D=1, DMA=2`, `0:30+30:46`) | — | **18.31 tok/s** |
| `--repeatable` 一致性 | 128/128 | **128/128** |
