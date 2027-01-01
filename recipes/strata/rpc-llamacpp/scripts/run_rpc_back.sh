#!/usr/bin/env bash
# Back PC: ggml-rpc-server in the foreground. Start it before the front PC.
# It has no authentication or encryption: bind the link address and firewall the port to the front PC.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/_common/lib.sh"

need_env LLAMA_HOME RPC_BIND
case "$RPC_BIND" in
  0.0.0.0|::|"[::]"|"*") die "bind the address of the link to the front PC, not every interface" ;;
esac
BIN="$LLAMA_HOME/build/bin/ggml-rpc-server"
[ -x "$BIN" ] || die "no $BIN; run build_llamacpp.sh on this PC"

args=(-H "$RPC_BIND" -p "${RPC_PORT:-50052}" -c)
[ -z "${RPC_DEVICE:-}" ] || args+=(-d "$RPC_DEVICE")
exec "$BIN" "${args[@]}" "$@"
