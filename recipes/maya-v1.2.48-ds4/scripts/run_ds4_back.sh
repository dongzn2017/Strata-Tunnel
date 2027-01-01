#!/usr/bin/env bash
# Back node: maya-ds4 part server in the foreground. Start it before the front node.
# Port 19090 has no authentication or encryption: firewall it to the front node only.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

need_env MAYA_ROOT MODEL_DIR CUDA_ARCH MAYA_POOL_BIND MAYA_POOL_PEER
export MAYA_POOL_BIND MAYA_POOL_PEER
export MAYA_MIXED_SHM="${MAYA_MIXED_SHM:-0}"
export MAYA_POOL_SKIP_DENSE="${MAYA_POOL_SKIP_DENSE:-1}"
export MAYA_POOL_TIMEOUT_MS="${MAYA_POOL_TIMEOUT_MS:-600000}"
# Mild cold-expert skipping; set the two weights to 0 to disable.
export MAYA_DS4_RESIDENT_SKIP_W="${MAYA_DS4_RESIDENT_SKIP_W:-0.04}"
export MAYA_DS4_DISK_SKIP_W="${MAYA_DS4_DISK_SKIP_W:-0.08}"
export MAYA_DS4_SKIP_KEEP_MIN="${MAYA_DS4_SKIP_KEEP_MIN:-4}"

BIN="${MAYA_DS4_BIN:-$(build_dir)/maya-ds4}"
PACK="${DS4_PACK:-$MODEL_DIR/maya-ds4}"
[ -x "$BIN" ] || die "no binary at $BIN; run build_maya_ds4.sh with this node's CUDA_ARCH"
[ -f "$PACK/ds4.txt" ] || die "no model index at $PACK; run sync_to_back.sh on the front node"

"$RECIPE_DIR/scripts/check_oomd.sh"
log_to_file back

# --mmap-experts on with --ssd-cache: "auto" would count the expert RAM twice.
exec "$BIN" \
  --pack "$PACK" \
  --part-serve "${MAYA_PART_PORT:-19090}" \
  --part-from "${MAYA_SPLIT:-25}" \
  --max-context "${ST_CONTEXT:-${MAYA_MAX_CONTEXT:-131072}}" \
  --ssd-cache "${MAYA_SSD_CACHE:-22}" \
  --mmap-experts on \
  --threads on \
  --dspark "${MAYA_DSPARK:-on}" \
  "$@"
