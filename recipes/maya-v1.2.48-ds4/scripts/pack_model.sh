#!/usr/bin/env bash
# Build the zero-copy maya-ds4/ index beside the GGUF shards (no weights are copied).
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

need_env MAYA_ROOT MODEL_DIR
PY="$(python_bin)"
[ -x "$PY" ] || die "no venv at $PY; run build_maya_ds4.sh first"

shards=("$MODEL_DIR"/DeepSeek-V4.1-Flash-1214-Maya-XS-IQ1_S-*-of-00005.gguf)
[ "${#shards[@]}" -eq 5 ] && [ -f "${shards[0]}" ] || die "expected 5 GGUF shards in $MODEL_DIR"
[ -f "$MODEL_DIR/dspark/dspark-xs2.json" ] || die "missing $MODEL_DIR/dspark/dspark-xs2.json"
[ -f "$MODEL_DIR/vision/vision.bin" ] || die "missing $MODEL_DIR/vision/vision.bin"

# pack_gguf.py looks for ../dspark and ../vision by default, so name both folders.
"$PY" "$MAYA_ROOT/tools/ds4/pack_gguf.py" \
  --model "$MODEL_DIR" \
  --drafter "$MODEL_DIR/dspark/dspark-xs2.json" \
  --vision "$MODEL_DIR/vision"

[ -f "$MODEL_DIR/maya-ds4/ds4.txt" ] || die "packing did not write $MODEL_DIR/maya-ds4/ds4.txt"
echo "DONE: $MODEL_DIR/maya-ds4"
