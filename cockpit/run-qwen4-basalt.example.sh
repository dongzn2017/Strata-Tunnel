#!/usr/bin/env bash
set -e
export LD_LIBRARY_PATH="/mnt/nvme4/engines/basalt-v0.10.0/cuda-lib:${LD_LIBRARY_PATH:-}"
export XDG_CACHE_HOME="/mnt/nvme4/cache"
cd /mnt/nvme4/engines/basalt-v0.10.0/basalt-v0.10.0-linux-x64
exec ./bin/basalt serve /mnt/nvme4/models/Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt \
  --max-context 262144 \
  --kv nvfp4 \
  --ple-io ram \
  --drafter dflash2 \
  --reasoning-budget-tokens 4096 \
  --vram-reserve-mib 300 \
  --host 127.0.0.1 \
  --port 8080
