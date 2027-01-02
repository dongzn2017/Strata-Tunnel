#!/usr/bin/env bash
# Front PC: llama-server using the back PC through ggml-rpc. Values come from profile.toml.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/_common/lib.sh"

need_env LLAMA_HOME MODEL_PATH
reject_bind_args "$@"
HOST="${BIND_HOST:-127.0.0.1}"
# llama-server reads LLAMA_API_KEY from the environment.
if ! is_loopback "$HOST"; then
  load_key LLAMA_API_KEY
  require_strong_key LLAMA_API_KEY "$HOST"
  export LLAMA_API_KEY
fi
BIN="$LLAMA_HOME/build/bin/llama-server"
[ -x "$BIN" ] || die "no $BIN; run build_llamacpp.sh on this PC"
[ -f "$MODEL_PATH" ] || die "no model at $MODEL_PATH; run agent/stage.py"

# ST_* from profile.toml wins, then LLAMA_* (config.env), then the floor-level default.
# Non-Maya engines keep free thinking: never inject --reasoning-budget.
args=(-m "$MODEL_PATH" --alias "${ST_MODEL_ID:-${LLAMA_MODEL_ID:-muse-glimmer-1.5-30b}}"
  --host "$HOST" --port "${ST_PORT:-${LLAMA_PORT:-8080}}"
  -c "${ST_CONTEXT:-${LLAMA_CONTEXT:-65536}}" -n "${ST_MAX_OUTPUT:-${LLAMA_MAX_OUTPUT:-16384}}"
  -np 1 --jinja)
[ -z "${LLAMA_RPC:-}" ] || args+=(--rpc "$LLAMA_RPC")
add_opt() { [ -z "${!2:-}" ] || args+=("$1" "${!2}"); }
add_opt -ngl LLAMA_NGL
add_opt -ts LLAMA_TENSOR_SPLIT
add_opt -ctk LLAMA_KV
add_opt -ctv LLAMA_KV
add_opt -t LLAMA_THREADS
add_opt -b LLAMA_BATCH
add_opt -ub LLAMA_UBATCH
add_opt -fa LLAMA_FLASH_ATTN
add_opt -md LLAMA_DRAFT_MODEL
add_opt --spec-type LLAMA_SPEC_TYPE
add_opt --draft-max LLAMA_DRAFT_MAX
add_opt --device-draft LLAMA_DEVICE_DRAFT
if [ "${ST_VISION:-${LLAMA_VISION:-off}}" = on ]; then
  need_env MMPROJ_PATH
  [ -f "$MMPROJ_PATH" ] || die "no projector at $MMPROJ_PATH; run agent/stage.py with --vision"
  args+=(--mmproj "$MMPROJ_PATH" --no-mmproj-offload)
fi

exec "$BIN" "${args[@]}" "$@"
