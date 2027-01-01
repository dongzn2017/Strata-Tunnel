#!/usr/bin/env bash
# MayaEngine v2.0.0 on one PC, in the foreground. Values come from profile.toml.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/_common/lib.sh"

need_env MAYA_DATA_DIR MODEL_PATH
reject_bind_args "$@"
HOST="${ST_HOST:-127.0.0.1}"
is_loopback "$HOST" || die "v2.0.0 takes a key only on the command line, where ps shows it: keep loopback and use an SSH tunnel"
[ "${ST_VISION:-off}" != on ] || die "pictures with this recipe are TODO(verify-on-host); set vision = false"
MAYA_BIN="${MAYA_BIN:-$HOME/.local/bin/maya}"
[ -x "$MAYA_BIN" ] || die "no $MAYA_BIN; run install_maya.sh first"
[ -f "$MODEL_PATH" ] || die "no model at $MODEL_PATH; run agent/stage.py"

# The thinking budget has no serve flag; it is read from server_settings.json.
"${PYTHON_BIN:-python3}" "$COMMON_DIR/merge_json.py" "${MAYA_CONFIG_DIR:-$MAYA_DATA_DIR/config}/server_settings.json" \
  "thinking_budget:int=${ST_THINKING_BUDGET:-4096}"

exec "$MAYA_BIN" serve --data-dir "$MAYA_DATA_DIR" \
  --model "${ST_MODEL_ID:-nemochonk}" --model-path "$MODEL_PATH" \
  --backend cuda --gpus "${MAYA_GPUS:-0}" \
  --host "$HOST" --port "${ST_PORT:-8080}" \
  --max-context "${ST_CONTEXT:-65536}" \
  --kv "${MAYA_KV:-q8}" --drafting "${MAYA_DRAFTING:-off}" \
  --ready-timeout "${MAYA_READY_TIMEOUT:-600}" "$@"
