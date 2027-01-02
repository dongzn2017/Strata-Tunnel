#!/usr/bin/env bash
# Clone and build the pinned MayaEngine v2.0.4 source release (monolith CUDA binary).
# Upstream ships v2.0.4 as source-only; pre-compiled installers remain on v2.0.3.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/_common/lib.sh"

need_env MAYA_HOME
need_cmd git cmake g++ nvcc python3
TAG=v2.0.4
COMMIT=85bd8da7dd8c01cf2375052f0748a27654a0f3e7

[ -e "$MAYA_HOME" ] || git clone --depth 1 --branch "$TAG" https://github.com/mw00/MayaEngine.git "$MAYA_HOME"
HEAD_COMMIT="$(git -C "$MAYA_HOME" rev-parse HEAD)"
[ "$HEAD_COMMIT" = "$COMMIT" ] || die "$MAYA_HOME is at $HEAD_COMMIT, not $TAG ($COMMIT); use a new MAYA_HOME"

cmake_args=(-S "$MAYA_HOME" -B "$MAYA_HOME/build" -DCMAKE_BUILD_TYPE=Release
  -DMAYA_ENABLE_CUDA=ON -DMAYA_MONOLITH=ON)
[ -z "${CUDA_ARCH:-}" ] || cmake_args+=(-DQ4_CUDA_ARCHITECTURES="$CUDA_ARCH")

cmake "${cmake_args[@]}"
cmake --build "$MAYA_HOME/build" -j "${JOBS:-$(nproc)}" --target maya-core
[ -x "$MAYA_HOME/build/maya-core" ] || die "build finished without $MAYA_HOME/build/maya-core"
echo "DONE: $MAYA_HOME/build/maya-core"
