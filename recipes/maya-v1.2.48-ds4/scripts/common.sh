# Sourced by the other scripts; not executed on its own.
RECIPE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MAYA_TAG="v1.2.48"
MAYA_COMMIT="580ba5b5aeb9c1d21c952ab5e4ce896f2374d0a8"

. "$RECIPE_DIR/../_common/lib.sh"

# The build and launch scripts derive the same per-GPU build directory.
build_dir() {
  need_env MAYA_ROOT CUDA_ARCH
  echo "${MAYA_BUILD_DIR:-$MAYA_ROOT/build-sm$CUDA_ARCH}"
}

python_bin() { echo "${PYTHON_BIN:-$MAYA_ROOT/.venv/bin/python}"; }

# Upstream v1.2.48 needs Python 3.10 or newer.
python_ok() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; }

# The listen address and key come from the environment only, so the checks cannot be bypassed.
reject_bind_args() {
  local arg
  for arg in "$@"; do
    case "$arg" in
      --ho*|--port*|--api*) die "pass the address, port and key as MAYA_HTTP_HOST / MAYA_HTTP_PORT / MAYA_API_KEY, not as $arg" ;;
    esac
  done
}

log_to_file() {
  local dir="${MAYA_LOG_DIR:-$MAYA_ROOT/logs}"
  mkdir -p "$dir"
  LOG_FILE="$dir/$1-$(date +%Y%m%d-%H%M%S).log"
  echo "log: $LOG_FILE"
  # Process substitution keeps the following exec in the foreground with its own PID.
  exec > >(tee -a "$LOG_FILE") 2>&1
}
