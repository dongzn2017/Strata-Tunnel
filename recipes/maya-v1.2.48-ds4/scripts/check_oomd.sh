#!/usr/bin/env bash
# Fails while systemd-oomd runs: it can kill tmux-spawn-*.scope during a 40 GB+ expert preload.
set -euo pipefail

if ! command -v systemctl >/dev/null 2>&1; then
  echo "INFO: systemctl not found; skipping systemd-oomd check."
  exit 0
fi

ACTIVE="$(systemctl is-active systemd-oomd 2>/dev/null || true)"
SOCKET="$(systemctl is-active systemd-oomd.socket 2>/dev/null || true)"
echo "systemd-oomd: service=${ACTIVE:-unknown}, socket=${SOCKET:-unknown}"

if [ "$ACTIVE" = "active" ] || [ "$SOCKET" = "active" ]; then
  echo "WARNING: systemd-oomd is active and may kill the engine during the expert preload." >&2
  echo "Ask the machine owner, then: sudo systemctl stop systemd-oomd.socket systemd-oomd && sudo systemctl disable systemd-oomd.socket systemd-oomd" >&2
  exit 1
fi
echo "OK: systemd-oomd is inactive."
