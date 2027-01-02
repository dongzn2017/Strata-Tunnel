#!/usr/bin/env bash
# MayaEngine v2.0.4 on one PC, in the foreground. Values come from profile.toml.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/_common/lib.sh"

need_env MAYA_DATA_DIR MODEL_PATH
reject_bind_args "$@"
HOST="${BIND_HOST:-127.0.0.1}"
# Upstream MayaEngine v2.0.4 built-in model key for Mistral 5 Nano is "nemochonk".
MODEL="${ST_MODEL_ID:-${MAYA_MODEL:-nemochonk}}"
[ "${ST_VISION:-off}" != on ] || die "this recipe runs text only; set vision = false"
[ -f "$MODEL_PATH" ] || die "no model at $MODEL_PATH; run agent/stage.py"
PY="${PYTHON_BIN:-python3}"

# Support both source-built v2.0.4 (MAYA_HOME/maya.sh + build/maya-core) and prebuilt MAYA_BIN.
USE_DEV_CORE=0
if [ -n "${MAYA_BIN:-}" ]; then
  LAUNCHER="$MAYA_BIN"
  [ -x "$LAUNCHER" ] || die "no $LAUNCHER; run install_maya.sh first"
  if [ -n "${MAYA_CORE_BIN:-}" ]; then
    [ -x "$MAYA_CORE_BIN" ] || die "no $MAYA_CORE_BIN; run install_maya.sh first"
    USE_DEV_CORE=1
  fi
else
  need_env MAYA_HOME
  LAUNCHER="$MAYA_HOME/maya.sh"
  MAYA_CORE_BIN="${MAYA_CORE_BIN:-$MAYA_HOME/build/maya-core}"
  [ -x "$LAUNCHER" ] || die "no $LAUNCHER; run install_maya.sh first"
  [ -x "$MAYA_CORE_BIN" ] || die "no $MAYA_CORE_BIN; run install_maya.sh first"
  USE_DEV_CORE=1
fi

DATA_DIR="$MAYA_DATA_DIR"
# Native thinking truncation (Maya only): v2.0.4 has no serve CLI flag for thinking_budget;
# it reads "thinking_budget" from server_settings.json (0 disables server-side truncation).
# Note: v2.0.4 has no server CLI/config default for reasoning_effort (per-request HTTP body only).
if [ -n "${ST_THINKING_BUDGET+x}" ]; then
  _tb="$ST_THINKING_BUDGET"
elif [ -n "${THINKING_BUDGET+x}" ]; then
  _tb="$THINKING_BUDGET"
elif [ -n "${MAYA_THINKING_BUDGET+x}" ]; then
  _tb="$MAYA_THINKING_BUDGET"
else
  _tb="4096"
fi
if [ -z "$_tb" ] || [ "$_tb" = "0" ]; then
  _tb="0"
elif [[ "$_tb" =~ ^[0-9]+$ ]]; then
  _tb="$((10#$_tb))"
else
  die "invalid THINKING_BUDGET='$_tb': must be empty or a non-negative integer"
fi
"$PY" "$COMMON_DIR/merge_json.py" "${MAYA_CONFIG_DIR:-$DATA_DIR/config}/server_settings.json" \
  "thinking_budget:int=$_tb"

# ST_* from profile.toml wins, then MAYA_* (your shell), then the floor-level default.
args=(serve --data-dir "$DATA_DIR" --model "$MODEL" --model-path "$MODEL_PATH"
  --backend cuda --gpus "${MAYA_GPUS:-0}"
  --host "$HOST" --port "${ST_PORT:-${MAYA_HTTP_PORT:-8080}}"
  --max-context "${ST_CONTEXT:-${MAYA_MAX_CONTEXT:-65536}}"
  --drafting "${MAYA_DRAFTING:-off}" --ready-timeout "${MAYA_READY_TIMEOUT:-600}")
if [ "$USE_DEV_CORE" -eq 1 ]; then
  args+=(--allow-dev-binary --core-bin "$MAYA_CORE_BIN")
fi
# Leave --kv unset by default so v2.0.4 applies its per-model default (Mistral 5 Nano supports Q8 KV in v2.0.4).
add_opt() { [ -z "${!2:-}" ] || args+=("$1" "${!2}"); }
add_opt --kv MAYA_KV
add_opt --vram-reserve-mib MAYA_VRAM_RESERVE_MIB
add_opt --cpu-threads MAYA_CPU_THREADS

# serve takes a key from --api-key (visible in ps) or from a saved config, so write a private one.
if ! is_loopback "$HOST"; then
  load_key MAYA_API_KEY
  require_strong_key MAYA_API_KEY "$HOST"
  CONFIG="$DATA_DIR/strata-tunnel/maya-$MODEL.json"
  MODEL="$MODEL" KEY="$MAYA_API_KEY" "$PY" - "$CONFIG" <<'PY'
import json, os, sys
path = sys.argv[1]
os.makedirs(os.path.dirname(path), exist_ok=True)
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.chmod(path, 0o600)
with os.fdopen(fd, "w") as handle:
    json.dump({"model_id": os.environ["MODEL"], "settings": {"api_key": os.environ["KEY"]}}, handle)
PY
  args+=(--config "$CONFIG")
fi

# When using --allow-dev-binary, v2.0.4 rejects --data-dir matching ambient MAYA_DATA_DIR.
if [ "$USE_DEV_CORE" -eq 1 ]; then
  exec env -u MAYA_DATA_DIR "$LAUNCHER" "${args[@]}" "$@"
fi
exec "$LAUNCHER" "${args[@]}" "$@"
