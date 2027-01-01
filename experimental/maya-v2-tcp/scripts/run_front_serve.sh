#!/usr/bin/env bash
# HTTP front node via `maya_app serve` plus the TCP stage split (experimental). Default layers 0:30.
set -euo pipefail

export LD_LIBRARY_PATH="${MAYA_CUDA_LIB_DIR:-${LD_LIBRARY_PATH:-}}"
export MAYA_Q4_LIVE_EXPERT_SWAPS="${MAYA_Q4_LIVE_EXPERT_SWAPS:-1}"
export MAYA_GLM53_DMA_MIN_T="${MAYA_GLM53_DMA_MIN_T:-2}"
export MAYA_MTP_MAX_DRAFT="${MAYA_MTP_MAX_DRAFT:-1}"

CUDA_ARCH="${CUDA_ARCH:?set CUDA_ARCH, e.g. 120}"
MAYA_ROOT="${MAYA_ROOT:-$HOME/maya-v2-tcp}"
MAYA_BIN="${MAYA_BIN:-$MAYA_ROOT/build-sm${CUDA_ARCH}/maya-core}"
MODEL_PATH="${MODEL_PATH:?set MODEL_PATH to the first GGUF shard}"
MAYA_TCP_PEER="${MAYA_TCP_PEER:?set MAYA_TCP_PEER to <back-node-ip>:19090}"
DATA_DIR="${MAYA_DATA_DIR:-$MAYA_ROOT/data}"
DIALECT="${MAYA_DIALECT:-glm53}"
HTTP_HOST="${MAYA_HTTP_HOST:-127.0.0.1}"
HTTP_PORT="${MAYA_HTTP_PORT:-8080}"

for arg in "$@"; do
  case "$arg" in
    --ho*|--api*) echo "ERROR: set MAYA_HTTP_HOST / MAYA_API_KEY instead of passing $arg" >&2; exit 1 ;;
  esac
done

# maya_app serve ignores the MAYA_API_KEY variable, so the key must go on the command line (visible in `ps`).
AUTH_ARGS=()
case "$HTTP_HOST" in
  127.*|localhost|::1) ;;
  *)
    if ! [[ "${MAYA_API_KEY:-}" =~ ^[A-Za-z0-9._~+/=-]{16,}$ ]]; then
      echo "ERROR: refusing to listen on $HTTP_HOST without MAYA_API_KEY (one key, 16+ characters)" >&2
      exit 1
    fi
    AUTH_ARGS=(--api-key "$MAYA_API_KEY")
    ;;
esac

mkdir -p "$DATA_DIR"
CORE_WRAPPER="$DATA_DIR/maya-core-tcp-front.sh"

# %q keeps values with spaces or shell characters from being re-interpreted in the wrapper.
{
  echo '#!/usr/bin/env bash'
  printf 'exec %q' "$MAYA_BIN"
  printf ' %q' \
    --stage-range "${MAYA_STAGE_RANGE:-0:30}" \
    --tcp-peer "$MAYA_TCP_PEER" \
    --tcp-timeout-ms "${MAYA_TCP_TIMEOUT_MS:-600000}" \
    --prefill-chunk "${MAYA_PREFILL_CHUNK:-512}" \
    --prompt-cache "${MAYA_PROMPT_CACHE:-4}" \
    --cpu-threads "${MAYA_CPU_THREADS:-12}" \
    --kv "${MAYA_KV:-q8}" \
    --drafting "${MAYA_DRAFTING:-mtp}"
  echo ' "$@"'
} > "$CORE_WRAPPER"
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
  --ready-timeout "${MAYA_READY_TIMEOUT:-240}" \
  --model "$DIALECT" \
  --model-path "$MODEL_PATH" \
  --backend cuda \
  --max-context "${MAYA_MAX_CONTEXT:-131072}" \
  ${AUTH_ARGS[@]+"${AUTH_ARGS[@]}"} \
  "$@"
