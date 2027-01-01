#!/usr/bin/env bash
# Optional helper: relax maya_app/registry.py GLM-5.3-Flash layer guard (45 -> 45/46)
# when running GLM-5.3-Flash Maya-S24 GGUFs that include blk.45 MTP layer.
set -euo pipefail
TARGET="${1:-/mnt/nvme4/maya-v2-tcp/maya_app/registry.py}"
python3 - "$TARGET" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text(encoding="utf-8")
cnt = s.count("n_layers != 45")
if cnt:
    p.write_text(s.replace("n_layers != 45", "n_layers not in (45, 46)"), encoding="utf-8")
    print(f"Patched {p} ({cnt} occurrences: n_layers != 45 -> not in (45, 46))")
else:
    print(f"Already patched: {p}")
PY
