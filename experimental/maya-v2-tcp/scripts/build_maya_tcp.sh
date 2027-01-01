#!/usr/bin/env bash
# Build MayaEngine v2.0.0 + the TCP stage split patch (Linux CUDA). Experimental and unmaintained.
# Usage: CUDA_ARCH=120 SRC_DIR=<dir> ./build_maya_tcp.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATCH_FILE="${PATCH_FILE:-$SCRIPT_DIR/../patches/maya-v2.0.0-tcp-phase2.5.patch}"
MAYA_REPO_URL="${MAYA_REPO_URL:-https://github.com/mw00/MayaEngine.git}"
MAYA_COMMIT="472f6512d9a12b147b810a45279159ec74799c27"
SRC_DIR="${SRC_DIR:-$HOME/maya-v2-tcp}"
CUDA_ARCH="${CUDA_ARCH:?set CUDA_ARCH to this GPU compute capability without the dot, e.g. 86 or 120}"
BUILD_DIR="${BUILD_DIR:-build-sm${CUDA_ARCH}}"
CMAKE_BUILD_TYPE="${CMAKE_BUILD_TYPE:-Release}"
JOBS="${JOBS:-$(nproc)}"

[ -f "$PATCH_FILE" ] || { echo "ERROR: patch not found: $PATCH_FILE" >&2; exit 1; }

if [ ! -d "$SRC_DIR/.git" ]; then
  echo "[1/4] Cloning MayaEngine v2.0.0 into $SRC_DIR ..."
  git clone --branch v2.0.0 --depth 1 "$MAYA_REPO_URL" "$SRC_DIR"
fi
HEAD_COMMIT="$(git -C "$SRC_DIR" rev-parse HEAD)"
if [ "$HEAD_COMMIT" != "$MAYA_COMMIT" ]; then
  echo "ERROR: $SRC_DIR is at $HEAD_COMMIT, not $MAYA_COMMIT; use another SRC_DIR" >&2
  exit 1
fi

echo "[2/4] Applying the TCP stage split patch ..."
cd "$SRC_DIR"
if git apply --reverse --check "$PATCH_FILE" 2>/dev/null; then
  echo "      Patch already applied; skipping."
else
  git apply --check "$PATCH_FILE"
  git apply "$PATCH_FILE"
fi

echo "[3/4] Configuring (CUDA_ARCH=${CUDA_ARCH}, BUILD_DIR=${BUILD_DIR}) ..."
cmake -S maya-core -B "$BUILD_DIR" \
  -DCMAKE_BUILD_TYPE="$CMAKE_BUILD_TYPE" \
  -DCMAKE_CUDA_ARCHITECTURES="$CUDA_ARCH" \
  -DMAYA_ENABLE_CUDA=ON

echo "[4/4] Building maya-core (-j${JOBS}) ..."
cmake --build "$BUILD_DIR" --target maya-core -j"$JOBS"

echo "DONE: $SRC_DIR/$BUILD_DIR/maya-core"
