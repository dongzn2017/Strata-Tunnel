# Sourced by recipe scripts; not executed on its own.
COMMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

die() { echo "ERROR: $*" >&2; exit 1; }

need_env() {
  local name
  for name in "$@"; do
    [ -n "${!name:-}" ] || die "set $name (the step env in profile.toml, or config.env)"
  done
}

need_cmd() {
  local name
  for name in "$@"; do
    command -v "$name" >/dev/null 2>&1 || die "missing command: $name"
  done
}

is_loopback() {
  case "$1" in
    127.*|localhost|::1) return 0 ;;
    *) return 1 ;;
  esac
}

# Address, port and key come from the environment only, so the checks cannot be bypassed.
reject_bind_args() {
  local arg
  for arg in "$@"; do
    case "$arg" in
      --ho*|--port*|--api*) die "set the address, port and key in the profile env, not as $arg" ;;
    esac
  done
}

# A key may come from a private file (API_KEY_FILE), so it never sits in profile.toml or the argv.
load_key() {
  local var="$1"
  [ -z "${!var:-}" ] && [ -n "${API_KEY_FILE:-}" ] || return 0
  [ -r "$API_KEY_FILE" ] || die "cannot read API_KEY_FILE"
  printf -v "$var" '%s' "$(head -n1 "$API_KEY_FILE" | tr -d '\r')"
}

# require_strong_key VAR HOST: servers may split the list on commas, so every part has to be long enough.
require_strong_key() {
  local var="$1" host="$2" part parts
  [ -n "${!var:-}" ] || die "refusing to listen on $host without $var"
  IFS=',' read -r -a parts <<< "${!var}"
  for part in "${parts[@]}"; do
    [[ "$part" =~ ^[A-Za-z0-9._~+/=-]{16,}$ ]] || die "refusing to listen on $host: every $var needs 16+ characters without spaces"
  done
}
