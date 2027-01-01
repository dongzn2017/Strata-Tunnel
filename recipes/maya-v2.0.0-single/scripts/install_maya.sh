#!/usr/bin/env bash
# Run the pinned MayaEngine installer that agent/stage.py downloaded and verified.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/_common/lib.sh"

need_env MAYA_INSTALLER MAYA_DATA_DIR
need_cmd sha256sum
SHA256=d58c409c203f54a8b0b8e515be398fae0afb59498f053fe533e3002641665735
[ -f "$MAYA_INSTALLER" ] || die "no installer at $MAYA_INSTALLER; run agent/stage.py"
[ -f "$MAYA_INSTALLER.sig" ] || die "no $MAYA_INSTALLER.sig; run agent/stage.py"
echo "$SHA256  $MAYA_INSTALLER" | sha256sum --check --status || die "installer SHA-256 mismatch"
exec sh "$MAYA_INSTALLER" --headless --data-dir "$MAYA_DATA_DIR" "$@"
