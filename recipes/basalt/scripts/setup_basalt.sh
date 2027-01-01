#!/usr/bin/env bash
# One-time setup of the unpacked Basalt release: Python environment and self check.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/_common/lib.sh"

need_env BASALT_HOME
need_cmd uv nvidia-smi
[ -f "$BASALT_HOME/pyproject.toml" ] || die "$BASALT_HOME has no pyproject.toml; run agent/stage.py first"
cd "$BASALT_HOME"
uv sync
./bin/basalt doctor
