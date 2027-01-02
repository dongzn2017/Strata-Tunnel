#!/usr/bin/env bash
# Clone the pinned Strata or PolyStrata tag and let its own setup download and verify the model.
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/_common/lib.sh"

need_env STRATA_HOME STRATA_FAMILY STRATA_MODEL
need_cmd git python3
case "$STRATA_FAMILY" in
  qwen4)
    REPO=https://github.com/simplexai-labs/PolyStrata.git
    TAG=v0.2.20-poly.20
    COMMIT=6d1d4bc6a21e001c523b2534456b1f67b8f65153
    # Without this the prebuilt engine comes from the latest release instead of the pinned one.
    export STRATA_POLY_PREBUILT_URL="${STRATA_POLY_PREBUILT_URL:-https://github.com/simplexai-labs/PolyStrata/releases/download/$TAG/}"
    ;;
  nemochonk|glimmer)   # upstream Strata v0.2.49 --family keys: nemochonk (Mistral 5 Nano), glimmer (Muse-Glimmer)
    REPO=https://github.com/Niko1221/Strata.git
    TAG=v0.2.49
    COMMIT=3a78c82f1db91b6caccec3d5a8b0a4a284372aa0
    ;;
  *) die "STRATA_FAMILY must be qwen4, nemochonk or glimmer" ;;
esac

[ -e "$STRATA_HOME" ] || git clone --depth 1 --branch "$TAG" "$REPO" "$STRATA_HOME"
HEAD_COMMIT="$(git -C "$STRATA_HOME" rev-parse HEAD)"
[ "$HEAD_COMMIT" = "$COMMIT" ] || die "$STRATA_HOME is at $HEAD_COMMIT, not $TAG ($COMMIT); use a new STRATA_HOME"

args=(--family "$STRATA_FAMILY" --model "$STRATA_MODEL" --context "${ST_CONTEXT:-${STRATA_CONTEXT:-131072}}" --yes --no-start)
if [ "${ST_VISION:-${STRATA_VISION:-off}}" = on ]; then args+=(--vision yes); else args+=(--vision no); fi
[ -z "${STRATA_KV:-}" ] || args+=(--kv "$STRATA_KV")
[ "${STRATA_DRAFTER:-}" != dflash2 ] || args+=(--drafter dflash2)

cd "$STRATA_HOME"
exec ./setup.sh "${args[@]}" "$@"
