#!/usr/bin/env bash
# Launch OpenAI-compatible HTTP :8080 Front node via maya_app serve + TCP stage split.
# Default values match 5070 (12GB VRAM + 64GB RAM, layers 0:30).
set -euo pipefail

export LD_LIBRARY_PATH="${MAYA_CUDA_LIB_DIR:-/mnt/nvme4/engines/shared-cuda13:${LD_LIBRARY_PATH:-}}"
export MAYA_Q4_LIVE_EXPERT_SWAPS="${MAYA_Q4_LIVE_EXPERT_SWAPS:-1}"
export MAYA_GLM53_DMA_MIN_T="${MAYA_GLM53_DMA_MIN_T:-2}"
export MAYA_MTP_MAX_DRAFT="${MAYA_MTP_MAX_DRAFT:-1}"
export MAYA_EXTRA_ALLOWED_HOSTS="${MAYA_EXTRA_ALLOWED_HOSTS:-127.0.0.1:18080,localhost:18080}"

MAYA_ROOT="${MAYA_ROOT:-/mnt/nvme4/maya-v2-tcp}"
MAYA_BIN="${MAYA_BIN:-$MAYA_ROOT/build-sm120/maya-core}"
MODEL_PATH="${MODEL_PATH:-${GLM53_MODEL:-/mnt/nvme4/models/GLM-5.3-Flash-Maya-S24/GLM-5.3-Flash-Maya-S24-IQ2_XXS_S-00001-of-00003.gguf}}"
DATA_DIR="${MAYA_DATA_DIR:-$MAYA_ROOT/data}"
DIALECT="${MAYA_DIALECT:-glm53}"
HTTP_HOST="${MAYA_HTTP_HOST:-127.0.0.1}"
HTTP_PORT="${MAYA_HTTP_PORT:-8080}"
READY_TIMEOUT="${MAYA_READY_TIMEOUT:-180}"
CORE_WRAPPER="${MAYA_DATA_DIR:-$MAYA_ROOT/data}/maya-core-tcp-front.sh"

mkdir -p "$DATA_DIR"

cat > "$CORE_WRAPPER" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}"
export MAYA_Q4_LIVE_EXPERT_SWAPS="${MAYA_Q4_LIVE_EXPERT_SWAPS}"
export MAYA_GLM53_DMA_MIN_T="${MAYA_GLM53_DMA_MIN_T}"
export MAYA_MTP_MAX_DRAFT="${MAYA_MTP_MAX_DRAFT}"
exec "${MAYA_BIN}" \\
  --stage-range "${MAYA_STAGE_RANGE:-0:30}" \\
  --tcp-peer "${MAYA_TCP_PEER:-10.77.0.2:19090}" \\
  --tcp-timeout-ms "${MAYA_TCP_TIMEOUT_MS:-600000}" \\
  --prefill-chunk "${MAYA_PREFILL_CHUNK:-512}" \\
  --prompt-cache "${MAYA_PROMPT_CACHE:-4}" \\
  --cpu-threads "${MAYA_CPU_THREADS:-12}" \\
  --kv "${MAYA_KV:-q8}" \\
  --drafting "${MAYA_DRAFTING:-mtp}" \\
  "\$@"
EOF
chmod +x "$CORE_WRAPPER"

cd "$MAYA_ROOT"
exec python3 -u -m maya_app \
  --data-dir "$DATA_DIR" \
  serve \
  --core-bin "$CORE_WRAPPER" \
  --allow-dev-binary \
  --dialect "$DIALECT" \
  --host "$HTTP_HOST" \
  --port "$HTTP_PORT" \
  --ready-timeout "$READY_TIMEOUT" \
  --model "$DIALECT" \
  --model-path "$MODEL_PATH" \
  --backend cuda \
  --max-context "${MAYA_MAX_CONTEXT:-131072}" \
  "$@"
