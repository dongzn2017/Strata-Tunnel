#!/usr/bin/env bash
# Run the pinned MayaEngine installer that agent/stage.py downloaded and verified.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/_common/lib.sh"

need_env MAYA_INSTALLER MAYA_DATA_DIR
need_cmd sha256sum
SHA256=e42029c02754fa82a738437ec855a00d41eb00172d61a9b5b790fceb2dee8d33
[ -f "$MAYA_INSTALLER" ] || die "no installer at $MAYA_INSTALLER; run agent/stage.py"
[ -f "$MAYA_INSTALLER.sig" ] || die "no $MAYA_INSTALLER.sig; run agent/stage.py"
echo "$SHA256  $MAYA_INSTALLER" | sha256sum --check --status || die "installer SHA-256 mismatch"
exec sh "$MAYA_INSTALLER" --headless --data-dir "$MAYA_DATA_DIR" "$@"
