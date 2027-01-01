#!/usr/bin/env bash
# Build MayaEngine v2.0.0 + TCP Stage Split Phase 2.5 patch (Linux CUDA).
# Usage:
#   CUDA_ARCH=120 BUILD_DIR=build-sm120 ./build_maya_tcp.sh
#   CUDA_ARCH=86  BUILD_DIR=build-sm86  ./build_maya_tcp.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATCH_FILE="${PATCH_FILE:-$SCRIPT_DIR/../patches/maya-v2.0.0-tcp-phase2.5.patch}"
MAYA_REPO_URL="${MAYA_REPO_URL:-https://github.com/mw00/MayaEngine.git}"
MAYA_BASE_REF="${MAYA_BASE_REF:-472f6512d9a1}"
SRC_DIR="${SRC_DIR:-$HOME/maya-v2-tcp}"
CUDA_ARCH="${CUDA_ARCH:-86}"
BUILD_DIR="${BUILD_DIR:-build-sm${CUDA_ARCH}}"
CMAKE_BUILD_TYPE="${CMAKE_BUILD_TYPE:-Release}"
JOBS="${JOBS:-$(nproc)}"

if [ ! -f "$PATCH_FILE" ]; then
  echo "ERROR: patch not found: $PATCH_FILE" >&2
  exit 1
fi

if [ ! -d "$SRC_DIR/.git" ]; then
  echo "[1/4] Cloning MayaEngine base ($MAYA_BASE_REF) into $SRC_DIR ..."
  git clone --branch v2.0.0 --depth 1 "$MAYA_REPO_URL" "$SRC_DIR"
else
  echo "[1/4] Reusing existing repo at $SRC_DIR"
fi

echo "[2/4] Checking & applying TCP Phase 2.5 patch ..."
cd "$SRC_DIR"
if git apply --reverse --check "$PATCH_FILE" 2>/dev/null; then
  echo "      Patch already applied; skipping."
else
  git apply --check "$PATCH_FILE"
  git apply "$PATCH_FILE"
  echo "      Patch applied cleanly."
fi

echo "[3/4] Configuring CMake (CUDA_ARCH=${CUDA_ARCH}, BUILD_DIR=${BUILD_DIR}) ..."
cmake -S maya-core -B "$BUILD_DIR" \
  -DCMAKE_BUILD_TYPE="$CMAKE_BUILD_TYPE" \
  -DCMAKE_CUDA_ARCHITECTURES="$CUDA_ARCH" \
  -DMAYA_ENABLE_CUDA=ON

echo "[4/4] Building maya-core (-j${JOBS}) ..."
cmake --build "$BUILD_DIR" --target maya-core -j"$JOBS"

echo "DONE: $SRC_DIR/$BUILD_DIR/maya-core"
