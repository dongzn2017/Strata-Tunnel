#!/usr/bin/env bash
# Clone Maya v1.2.48, build maya-ds4 for this node's GPU, and create the pinned venv.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

need_env MAYA_ROOT CUDA_ARCH
need_cmd git cmake nvcc g++ python3
python_ok python3 || die "needs Python 3.10 or newer"
BUILD_DIR="$(build_dir)"
REPO_URL="${MAYA_REPO_URL:-https://github.com/mw00/project-maya.git}"

if [ ! -e "$MAYA_ROOT" ]; then
  git clone --depth 1 --branch "$MAYA_TAG" "$REPO_URL" "$MAYA_ROOT"
fi
HEAD_COMMIT="$(git -C "$MAYA_ROOT" rev-parse HEAD)"
[ "$HEAD_COMMIT" = "$MAYA_COMMIT" ] ||
  die "$MAYA_ROOT is at $HEAD_COMMIT, not $MAYA_TAG ($MAYA_COMMIT); use a new MAYA_ROOT"

cmake_args=(-S "$MAYA_ROOT" -B "$BUILD_DIR" -DCMAKE_BUILD_TYPE=Release
  -DMAYA_ENABLE_CUDA=ON -DMAYA_BUILD_TESTS=OFF "-DCMAKE_CUDA_ARCHITECTURES=$CUDA_ARCH")
# Set HOST_COMPILER=g++-14 (or similar) when nvcc rejects the system compiler.
[ -z "${HOST_COMPILER:-}" ] || cmake_args+=("-DCMAKE_CUDA_HOST_COMPILER=$HOST_COMPILER")
cmake "${cmake_args[@]}"
cmake --build "$BUILD_DIR" --target maya-ds4 -j "${JOBS:-$(nproc)}"

[ -x "$BUILD_DIR/maya-ds4" ] || die "build finished but $BUILD_DIR/maya-ds4 is missing"

python3 -m venv "$MAYA_ROOT/.venv"
"$MAYA_ROOT/.venv/bin/python" -m pip install --quiet -r "$RECIPE_DIR/requirements.txt"
"$MAYA_ROOT/.venv/bin/python" -c 'import jinja2, regex, numpy, PIL, jsonschema'

"$BUILD_DIR/maya-ds4" --version || true
echo "DONE: $BUILD_DIR/maya-ds4 and $MAYA_ROOT/.venv"
