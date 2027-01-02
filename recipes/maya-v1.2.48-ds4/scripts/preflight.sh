#!/usr/bin/env bash
# Read-only hardware and toolchain check. Usage: preflight.sh front|back
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

ROLE="${1:-}"
case "$ROLE" in
  front) MIN_RAM_GB=58 ;;
  back) MIN_RAM_GB=28 ;;
  *) die "usage: preflight.sh front|back" ;;
esac
need_env MAYA_ROOT MODEL_DIR CUDA_ARCH
PROBLEMS=0
problem() { echo "PROBLEM: $*"; PROBLEMS=$((PROBLEMS + 1)); }

export PATH="$PATH:/usr/local/cuda/bin"
[ "$(uname -s)" = "Linux" ] && [ "$(uname -m)" = "x86_64" ] || problem "needs Linux x86-64"

for tool in nvidia-smi nvcc g++ cmake git curl python3 sha256sum tee ssh rsync; do
  command -v "$tool" >/dev/null 2>&1 || problem "missing command: $tool"
done

if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total,memory.used,compute_cap --format=csv,noheader
  CAP="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader | head -n1 | tr -d ' .')"
  [ "$CAP" = "$CUDA_ARCH" ] || problem "CUDA_ARCH=$CUDA_ARCH but GPU 0 is compute capability $CAP"
  VRAM="$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -n1)"
  [ "$VRAM" -ge 11000 ] || problem "GPU 0 has ${VRAM} MiB; this recipe was run with 12 GB cards"
fi

RAM_GB="$(awk '/MemTotal/ {printf "%d", $2 / 1048576}' /proc/meminfo)"
echo "RAM: ${RAM_GB} GB"
[ "$RAM_GB" -ge "$MIN_RAM_GB" ] || problem "$ROLE node needs about ${MIN_RAM_GB}+ GB RAM (64 GB front, 32 GB back)"

PARENT="$MODEL_DIR"
while [ ! -d "$PARENT" ]; do PARENT="$(dirname "$PARENT")"; done
FREE_GB="$(df -BG --output=avail "$PARENT" | tail -n1 | tr -dc '0-9')"
HAVE_GB=0
[ ! -d "$MODEL_DIR" ] || HAVE_GB="$(du -sL --apparent-size -BG "$MODEL_DIR" | cut -f1 | tr -dc '0-9')"
echo "disk free at $PARENT: ${FREE_GB} GB, already in MODEL_DIR: ${HAVE_GB} GB"
[ "$((FREE_GB + HAVE_GB))" -ge 285 ] || problem "weights and index need about 285 GB on NVMe"

command -v cmake >/dev/null 2>&1 && cmake --version | head -n1
command -v nvcc >/dev/null 2>&1 && nvcc --version | grep -i release || true
if command -v python3 >/dev/null 2>&1; then
  python3 --version
  python_ok python3 || problem "needs Python 3.10 or newer"
  python3 -c 'import venv, ensurepip' 2>/dev/null || problem "python3 venv support missing (Debian/Ubuntu: python3-venv)"
fi

"$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/check_oomd.sh" || problem "systemd-oomd is active"

if [ "$PROBLEMS" -gt 0 ]; then
  echo "PREFLIGHT FAILED: $PROBLEMS problem(s)"
  exit 1
fi
echo "PREFLIGHT OK ($ROLE)"
