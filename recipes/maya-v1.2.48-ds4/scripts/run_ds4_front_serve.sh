#!/usr/bin/env bash
# Front node: renders ds4_front.json, then runs the Maya HTTP server in the foreground.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

need_env MAYA_ROOT MODEL_DIR CUDA_ARCH
export MAYA_ROOT MODEL_DIR
export MAYA_HTTP_HOST="${MAYA_HTTP_HOST:-127.0.0.1}"
export MAYA_HTTP_PORT="${MAYA_HTTP_PORT:-8080}"

# The server reads MAYA_API_KEY from the environment, so the key never appears in `ps`.
if ! is_loopback "$MAYA_HTTP_HOST"; then
  [ -n "${MAYA_API_KEY:-}" ] || die "refusing to listen on $MAYA_HTTP_HOST without MAYA_API_KEY"
  [ "${#MAYA_API_KEY}" -ge 16 ] || die "MAYA_API_KEY must be at least 16 characters"
  export MAYA_API_KEY
fi

export MAYA_DS4_BIN="${MAYA_DS4_BIN:-$(build_dir)/maya-ds4}"
export LD_LIBRARY_PATH="${MAYA_CUDA_LIB_DIR:-${LD_LIBRARY_PATH:-}}"
export MAYA_PART_PORT="${MAYA_PART_PORT:-19090}"
export MAYA_MAX_CONTEXT="${MAYA_MAX_CONTEXT:-131072}"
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
[ -f "$MODEL_DIR/maya-ds4/ds4.txt" ] || die "no model index; run pack_model.sh first"
# The engine imports these only when a picture arrives, so check before serving.
"$PY" -c 'import jinja2, regex, numpy, PIL' || die "run: $PY -m pip install -r $RECIPE_DIR/requirements.txt"

if [ -z "${DS4_SERVE_CONFIG:-}" ]; then
  need_env MAYA_BACK_IP
  export MAYA_BACK_IP
  DS4_SERVE_CONFIG="$MAYA_ROOT/ds4_front.json"
  "$PY" "$RECIPE_DIR/scripts/render_config.py" "$RECIPE_DIR/ds4_front.example.json" "$DS4_SERVE_CONFIG"
fi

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
