#!/usr/bin/env bash
# Build llama-server and ggml-rpc-server from the pinned tag. Run on both PCs.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/_common/lib.sh"

need_env LLAMA_HOME
need_cmd git cmake g++ nvcc
TAG=b13800
COMMIT=3234c400b5191de9bab75da54f77ef7c700f6f34

[ -e "$LLAMA_HOME" ] || git clone --depth 1 --branch "$TAG" https://github.com/ggml-org/llama.cpp.git "$LLAMA_HOME"
HEAD_COMMIT="$(git -C "$LLAMA_HOME" rev-parse HEAD)"
[ "$HEAD_COMMIT" = "$COMMIT" ] || die "$LLAMA_HOME is at $HEAD_COMMIT, not $TAG ($COMMIT); use a new LLAMA_HOME"

cmake -S "$LLAMA_HOME" -B "$LLAMA_HOME/build" -DGGML_CUDA=ON -DGGML_RPC=ON -DCMAKE_BUILD_TYPE=Release
cmake --build "$LLAMA_HOME/build" --config Release -j "${JOBS:-$(nproc)}" --target llama-server ggml-rpc-server
