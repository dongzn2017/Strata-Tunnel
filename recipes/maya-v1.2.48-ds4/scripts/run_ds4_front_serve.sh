#!/usr/bin/env bash
# Front node: renders ds4_front.json, then runs the Maya HTTP server in the foreground.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

need_env MAYA_ROOT MODEL_DIR CUDA_ARCH
export MAYA_ROOT MODEL_DIR
# Profile values (ST_*, injected by agent/profiles.py) win over config.env and the defaults here.
export MAYA_HTTP_HOST="${BIND_HOST:-${MAYA_HTTP_HOST:-127.0.0.1}}"
export MAYA_HTTP_PORT="${ST_PORT:-${MAYA_HTTP_PORT:-8080}}"
[ "${ST_VISION:-off}" != on ] || die "set vision = false: under MAYA_MIXED_FRONT the engine answers 'pictures are not read with two GPUs'"

# The server reads MAYA_API_KEY from the environment, so the key never appears in `ps`.
reject_bind_args "$@"
if ! is_loopback "$MAYA_HTTP_HOST"; then
  load_key MAYA_API_KEY
  require_strong_key MAYA_API_KEY "$MAYA_HTTP_HOST"
  export MAYA_API_KEY
fi

export MAYA_DS4_BIN="${MAYA_DS4_BIN:-$(build_dir)/maya-ds4}"
export DS4_PACK="${DS4_PACK:-$MODEL_DIR/maya-ds4}"
export LD_LIBRARY_PATH="${MAYA_CUDA_LIB_DIR:-${LD_LIBRARY_PATH:-}}"
export MAYA_PART_PORT="${MAYA_PART_PORT:-19090}"
export MAYA_MAX_CONTEXT="${ST_CONTEXT:-${MAYA_MAX_CONTEXT:-131072}}"

# Native thinking truncation: ST_THINKING_BUDGET > THINKING_BUDGET > MAYA_THINKING_BUDGET > 4096.
# Explicit 0 or empty writes "thinking_budget": 0 so v1.2.48 disables truncation (instead of defaulting to 32768).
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
  export MAYA_THINKING_BUDGET="0"
elif [[ "$_tb" =~ ^[0-9]+$ ]]; then
  export MAYA_THINKING_BUDGET="$((10#$_tb))"
else
  die "invalid THINKING_BUDGET='$_tb': must be empty or a non-negative integer"
fi

# Optional soft prompt hint: none | low | medium | high | integer 1..100 (empty = omit).
_re="${ST_REASONING_EFFORT:-${REASONING_EFFORT:-${MAYA_REASONING_EFFORT:-}}}"
if [ -n "$_re" ]; then
  case "$_re" in
    none|low|medium|high) ;;
    *)
      if [[ "$_re" =~ ^[0-9]+$ ]] && [ "$((10#$_re))" -ge 1 ] && [ "$((10#$_re))" -le 100 ]; then
        _re="$((10#$_re))"
      else
        die "invalid REASONING_EFFORT='$_re': allowed values are none, low, medium, high, or integer 1..100 (for token caps use THINKING_BUDGET)"
      fi
      ;;
  esac
fi
export MAYA_REASONING_EFFORT="$_re"

export MAYA_MODEL_NAME="${ST_MODEL_ID:-ds4-1214-maya-xs}"
MAYA_MAX_OUTPUT="${ST_MAX_OUTPUT:-${MAYA_MAX_OUTPUT:-16384}}"
export MAYA_SSD_CACHE="${MAYA_SSD_CACHE:-44}"
export MAYA_DSPARK="${MAYA_DSPARK:-on}"
export MAYA_SPLIT="${MAYA_SPLIT:-25}"
export MAYA_MIXED_SHM="${MAYA_MIXED_SHM:-0}"
export MAYA_POOL_TIMEOUT_MS="${MAYA_POOL_TIMEOUT_MS:-600000}"
export MAYA_DS4_RESIDENT_SKIP_W="${MAYA_DS4_RESIDENT_SKIP_W:-0.04}"
export MAYA_DS4_DISK_SKIP_W="${MAYA_DS4_DISK_SKIP_W:-0.08}"
export MAYA_DS4_SKIP_KEEP_MIN="${MAYA_DS4_SKIP_KEEP_MIN:-4}"

PY="$(python_bin)"
[ -x "$PY" ] || die "no venv at $PY; run build_maya_ds4.sh first"
[ -x "$MAYA_DS4_BIN" ] || die "no binary at $MAYA_DS4_BIN; run build_maya_ds4.sh with this node's CUDA_ARCH"
[ -f "$DS4_PACK/ds4.txt" ] || die "no model index at $DS4_PACK; run pack_model.sh first"
# The engine imports these only when a picture arrives, so check before serving.
"$PY" -c 'import jinja2, regex, numpy, PIL, jsonschema' || die "run: $PY -m pip install -r $RECIPE_DIR/requirements.txt"

if [ -z "${DS4_SERVE_CONFIG:-}" ]; then
  need_env MAYA_BACK_IP
  export MAYA_BACK_IP
  RUNTIME_DIR="${MAYA_RUNTIME_DIR:-$MAYA_ROOT}"
  mkdir -p "$RUNTIME_DIR"
  DS4_SERVE_CONFIG="$RUNTIME_DIR/ds4_front.json"
  "$PY" "$RECIPE_DIR/scripts/render_config.py" "$RECIPE_DIR/ds4_front.example.json" "$DS4_SERVE_CONFIG"
fi
# The default output length has no serve flag; the server reads it from this file beside the config.
"$PY" "$COMMON_DIR/merge_json.py" "${DS4_SERVE_CONFIG%.json}.shared-settings.json" "max_tokens:int=$MAYA_MAX_OUTPUT"

"$RECIPE_DIR/scripts/check_oomd.sh"
log_to_file front

cd "$MAYA_ROOT"
exec "$PY" -u -m serve.server \
  --engine maya \
  --config "$DS4_SERVE_CONFIG" \
  --host "$MAYA_HTTP_HOST" \
  --port "$MAYA_HTTP_PORT" \
  --fit-max-tokens \
  "$@"
