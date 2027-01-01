#!/usr/bin/env bash
# Download the pinned Maya-XS weights, DSpark drafter and vision tower (about 265 GB), resumable.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

need_env MODEL_DIR
need_cmd curl sha256sum
HF_REPO="peasantsmith/DeepSeek-V4.1-Flash-1214-Maya-GGUF"
HF_REVISION="44a69fda788a7faacb54b71e49fdbe35244bcbaa"
HF_ENDPOINT="${HF_ENDPOINT:-https://huggingface.co}"

mkdir -p "$MODEL_DIR/dspark" "$MODEL_DIR/vision"
while read -r sum remote; do
  [ -n "$sum" ] || continue
  # GGUF shards sit at the top of MODEL_DIR; drafter and vision keep their folders.
  case "$remote" in
    Maya-XS/*) dst="$MODEL_DIR/${remote#Maya-XS/}" ;;
    *) dst="$MODEL_DIR/$remote" ;;
  esac
  if [ -f "$dst" ] && echo "$sum  $dst" | sha256sum --check --status; then
    echo "ok (already verified): $dst"
    continue
  fi
  echo "downloading $remote"
  curl --fail --location --retry 5 --retry-delay 5 --continue-at - \
    --output "$dst.part" "$HF_ENDPOINT/$HF_REPO/resolve/$HF_REVISION/$remote"
  echo "$sum  $dst.part" | sha256sum --check --status ||
    die "SHA-256 mismatch for $remote; delete $dst.part and retry"
  mv "$dst.part" "$dst"
done < "$RECIPE_DIR/weights.sha256"
echo "DONE: weights verified in $MODEL_DIR"
