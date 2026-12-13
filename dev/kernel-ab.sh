#!/bin/bash
# Build a baseline kernel with one patch dropped, then restore the full set.
#
#   dev/kernel-ab.sh <patch name or number prefix, e.g. 0006> [--keep-baseline]
#
# The baseline Image lands in build/ab/<slug>/Image.  Without
# --keep-baseline the canonical (full patch set) kernel is rebuilt
# afterwards, so build/kernel/Image always ends up canonical.
#
# Dropping the patch changes the patch-set stamp, which makes the next
# build reset to `pristine` and replay the remaining set, so the dropped
# patch's changes are really gone (including any files it added).
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
DROP="${1:?usage: dev/kernel-ab.sh <patch, e.g. 0006> [--keep-baseline]}"
KEEP="${2:-}"

MATCH="$(compgen -G "$P/patches/kernel/${DROP}*.patch" | head -1 || true)"
if [ -z "$MATCH" ]; then
    echo "no patch matches '$DROP' in patches/kernel/" >&2
    exit 1
fi
SLUG="$(basename "$MATCH" .patch)"
OUTDIR="$P/build/ab/$SLUG"
JOBS="${JOBS:-8}"
export JOBS
mkdir -p "$P/build/ab"

mv -f "$MATCH" "$OUTDIR.patch.dropped"
restore_trap() {
    mv -f "$OUTDIR.patch.dropped" "$P/patches/kernel/$SLUG.patch" 2>/dev/null || true
}
trap restore_trap EXIT

make -C "$P" kernel
mkdir -p "$OUTDIR"
cp -f "$P/build/kernel/Image" "$OUTDIR/Image"
echo "baseline saved: $OUTDIR/Image (patch $SLUG dropped)"

restore_trap
trap - EXIT

if [ "$KEEP" != "--keep-baseline" ]; then
    make -C "$P" kernel
    echo "canonical kernel restored: $P/build/kernel/Image"
fi
