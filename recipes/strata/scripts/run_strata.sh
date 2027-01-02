#!/usr/bin/env bash
# Strata / PolyStrata server in the foreground. Values come from profile.toml (agent/profiles.py exec).
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/_common/lib.sh"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

need_env STRATA_HOME
reject_bind_args "$@"
HOST="${BIND_HOST:-127.0.0.1}"
# The server reads STRATA_API_KEY from the environment, so the key never appears in `ps`.
if ! is_loopback "$HOST"; then
  load_key STRATA_API_KEY
  require_strong_key STRATA_API_KEY "$HOST"
  export STRATA_API_KEY
fi

PY="${PYTHON_BIN:-$STRATA_HOME/terminal/.venv/bin/python}"
[ -x "$PY" ] || die "no Python at $PY; run setup_strata.sh first"
if [ -z "${STRATA_CONFIG:-}" ]; then
  configs=()
  for file in "$STRATA_HOME"/terminal/strata-*.json; do
    case "$file" in *.st.json|*.shared-settings.json) ;; *) [ ! -f "$file" ] || configs+=("$file") ;; esac
  done
  [ "${#configs[@]}" -eq 1 ] || die "set STRATA_CONFIG to one run config; found: ${configs[*]:-none, run setup_strata.sh}"
  STRATA_CONFIG="${configs[0]}"
fi
if [ -n "${STRATA_RUNTIME_DIR:-}" ]; then
  mkdir -p "$STRATA_RUNTIME_DIR"
  OUT="$STRATA_RUNTIME_DIR/$(basename "${STRATA_CONFIG%.json}").st.json"
else
  OUT="${STRATA_CONFIG%.json}.st.json"
fi
"$PY" "$SCRIPT_DIR/render_config.py" "$STRATA_CONFIG" "$OUT"

cd "$STRATA_HOME"
exec "$PY" -u terminal/serve/server.py --engine strata --config "$OUT" \
  --host "$HOST" --port "${ST_PORT:-${STRATA_PORT:-8080}}" --idle-unload "${STRATA_IDLE_UNLOAD:-0}" "$@"
