# Sourced by the other scripts; not executed on its own.
RECIPE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MAYA_TAG="v1.2.48"
MAYA_COMMIT="580ba5b5aeb9c1d21c952ab5e4ce896f2374d0a8"

die() { echo "ERROR: $*" >&2; exit 1; }

need_env() {
  local name
  for name in "$@"; do
    [ -n "${!name:-}" ] || die "set $name (see config.example.env)"
  done
}

need_cmd() {
  local name
  for name in "$@"; do
    command -v "$name" >/dev/null 2>&1 || die "missing command: $name"
  done
}

# The build and launch scripts derive the same per-GPU build directory.
build_dir() {
  need_env MAYA_ROOT CUDA_ARCH
  echo "${MAYA_BUILD_DIR:-$MAYA_ROOT/build-sm$CUDA_ARCH}"
}

python_bin() { echo "${PYTHON_BIN:-$MAYA_ROOT/.venv/bin/python}"; }

# numpy 2.5.3 in requirements.txt has no build for older Python.
python_ok() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; }

is_loopback() {
  case "$1" in
    127.*|localhost|::1) return 0 ;;
    *) return 1 ;;
  esac
}

# The listen address and key come from the environment only, so the checks cannot be bypassed.
reject_bind_args() {
  local arg
  for arg in "$@"; do
    case "$arg" in
      --ho*|--api*) die "pass the address and key as MAYA_HTTP_HOST / MAYA_API_KEY, not as $arg" ;;
    esac
  done
}

# The server splits MAYA_API_KEY on commas, so every part has to be long enough.
require_strong_key() {
  local key keys
  [ -n "${MAYA_API_KEY:-}" ] || die "refusing to listen on $1 without MAYA_API_KEY"
  IFS=',' read -r -a keys <<< "$MAYA_API_KEY"
  for key in "${keys[@]}"; do
    [[ "$key" =~ ^[A-Za-z0-9._~+/=-]{16,}$ ]] || die "refusing to listen on $1: every MAYA_API_KEY needs 16+ characters without spaces"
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
