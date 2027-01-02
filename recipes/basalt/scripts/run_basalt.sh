#!/usr/bin/env bash
# Basalt server in the foreground. Values come from profile.toml (agent/profiles.py exec).
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/_common/lib.sh"

need_env BASALT_HOME MODEL_PATH
reject_bind_args "$@"
HOST="${BIND_HOST:-127.0.0.1}"
[ -x "$BASALT_HOME/bin/basalt" ] || die "no $BASALT_HOME/bin/basalt; run agent/stage.py and setup_basalt.sh"
[ -f "$MODEL_PATH" ] || die "no model pack at $MODEL_PATH; run agent/stage.py"

# ST_* from profile.toml wins, then BASALT_* (config.env), then the floor-level default.
# Non-Maya engines keep free thinking: never inject --reasoning-budget-tokens.
args=(serve --model "$MODEL_PATH" --alias "${ST_MODEL_ID:-${BASALT_MODEL_ID:-qwen4-35b-a3b}}"
  --host "$HOST" --port "${ST_PORT:-${BASALT_PORT:-8080}}"
  --max-context "${ST_CONTEXT:-${BASALT_CONTEXT:-131072}}"
  --fit-max-tokens)
# A knob becomes a flag only when it is set, so the engine keeps its own default otherwise.
add_opt() { [ -z "${!2:-}" ] || args+=("$1" "${!2}"); }
add_opt --kv BASALT_KV
add_opt --ple-io BASALT_PLE_IO
add_opt --vram-reserve-mib BASALT_VRAM_RESERVE_MIB
add_opt --kv-resident BASALT_KV_RESIDENT
add_opt --pool-workers BASALT_POOL_WORKERS
add_opt --drafter BASALT_DRAFTER
add_opt --spec BASALT_SPEC
[ "${ST_VISION:-${BASALT_VISION:-off}}" != on ] || args+=(--vision dynamic)
[ "${BASALT_MEDIA_CACHE:-off}" != on ] || args+=(--media-cache)

# The key is passed as a file so it never shows up in the process list.
if ! is_loopback "$HOST"; then
  need_env API_KEY_FILE
  load_key file_key
  require_strong_key file_key "$HOST"
  args+=(--api-key-file "$API_KEY_FILE")
fi

cd "$BASALT_HOME"
exec ./bin/basalt "${args[@]}" "$@"
