#!/usr/bin/env bash
# Copy weights and index from this node to the back node and repoint model_dir there.
# Usage: BACK_SSH=<ssh-alias> BACK_MODEL_DIR=<absolute path on back> sync_to_back.sh
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

need_env MODEL_DIR BACK_SSH BACK_MODEL_DIR
need_cmd rsync ssh
[ -f "$MODEL_DIR/maya-ds4/ds4.txt" ] || die "run pack_model.sh first"
[[ "$BACK_MODEL_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "BACK_MODEL_DIR must be an absolute path without spaces"
[[ "$BACK_SSH" =~ ^[A-Za-z0-9._@-]+$ && "$BACK_SSH" != -* ]] || die "BACK_SSH must be a plain SSH alias"

ssh "$BACK_SSH" "mkdir -p '$BACK_MODEL_DIR'"
rsync -a --partial --info=progress2 "$MODEL_DIR/" "$BACK_SSH:$BACK_MODEL_DIR/"
ssh "$BACK_SSH" "sed -i 's|^model_dir .*|model_dir $BACK_MODEL_DIR|' '$BACK_MODEL_DIR/maya-ds4/ds4.txt' && grep '^model_dir ' '$BACK_MODEL_DIR/maya-ds4/ds4.txt'"
echo "DONE: $BACK_SSH:$BACK_MODEL_DIR"
