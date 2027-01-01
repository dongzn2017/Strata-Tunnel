#!/usr/bin/env bash
# Launch headless TCP Back worker for MayaEngine v2.0.0-tcp-phase2.5.
# Default values match 3060 (12GB VRAM + 32GB RAM, layers 30:46).
set -euo pipefail

export LD_LIBRARY_PATH="${MAYA_CUDA_LIB_DIR:-${LD_LIBRARY_PATH:-}}"
export MAYA_Q4_LIVE_EXPERT_SWAPS="${MAYA_Q4_LIVE_EXPERT_SWAPS:-1}"
export MAYA_GLM53_DMA_MIN_T="${MAYA_GLM53_DMA_MIN_T:-2}"
export MAYA_MTP_MAX_DRAFT="${MAYA_MTP_MAX_DRAFT:-1}"

MAYA_BIN="${MAYA_BIN:-$HOME/maya-v2-tcp/build-sm86/maya-core}"
MODEL_PATH="${MODEL_PATH:-${GLM53_MODEL:-$HOME/models/GLM-5.3-Flash-Maya-S24/GLM-5.3-Flash-Maya-S24-IQ2_XXS_S-00001-of-00003.gguf}}"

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
  --tcp-listen "${MAYA_TCP_LISTEN:-10.77.0.2:19090}" \
  "$@"
