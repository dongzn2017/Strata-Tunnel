#!/usr/bin/env bash
# Headless TCP back worker (experimental). Defaults fit a 12 GB + 32 GB node with layers 30:46.
# The link has no authentication at all: firewall the port to the front node only.
set -euo pipefail

export LD_LIBRARY_PATH="${MAYA_CUDA_LIB_DIR:-${LD_LIBRARY_PATH:-}}"
export MAYA_Q4_LIVE_EXPERT_SWAPS="${MAYA_Q4_LIVE_EXPERT_SWAPS:-1}"
export MAYA_GLM53_DMA_MIN_T="${MAYA_GLM53_DMA_MIN_T:-2}"
export MAYA_MTP_MAX_DRAFT="${MAYA_MTP_MAX_DRAFT:-1}"

CUDA_ARCH="${CUDA_ARCH:?set CUDA_ARCH, e.g. 86}"
MAYA_BIN="${MAYA_BIN:-$HOME/maya-v2-tcp/build-sm${CUDA_ARCH}/maya-core}"
MODEL_PATH="${MODEL_PATH:?set MODEL_PATH to the first GGUF shard}"
MAYA_TCP_LISTEN="${MAYA_TCP_LISTEN:?set MAYA_TCP_LISTEN to <this-node-ip>:19090}"

exec "$MAYA_BIN" \
  --model "$MODEL_PATH" \
  --backend cuda \
  --max-context "${MAYA_MAX_CONTEXT:-131072}" \
  --prefill-chunk "${MAYA_PREFILL_CHUNK:-512}" \
  --reserve-gb "${MAYA_RESERVE_GB:-0.2}" \
  --ram-gb "${MAYA_RAM_GB:-26}" \
  --prompt-cache "${MAYA_PROMPT_CACHE:-4}" \
  --cpu-threads "${MAYA_CPU_THREADS:-12}" \
  --tcp-timeout-ms "${MAYA_TCP_TIMEOUT_MS:-600000}" \
  --kv "${MAYA_KV:-q8}" \
  --drafting "${MAYA_DRAFTING:-mtp}" \
  --stage-range "${MAYA_STAGE_RANGE:-30:46}" \
  --tcp-listen "$MAYA_TCP_LISTEN" \
  "$@"
