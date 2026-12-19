#!/bin/bash
# Build a baseline kernel, then restore the canonical one.
#
#   scripts/kernel-ab.sh <patch name or number prefix, e.g. 0005> [--keep-baseline]
#   scripts/kernel-ab.sh daxfs:<git ref> [--keep-baseline]
#
# The baseline Image lands in build/ab/<slug>/Image.  Without
# --keep-baseline the canonical kernel is rebuilt afterwards, so
# build/kernel/Image always ends up canonical.
#
# Dropping a patch changes the patch-set stamp, which makes the next build
# reset to `pristine` and replay the remaining set, so the dropped patch's
# changes are really gone (including any files it added).
#
# daxfs is source in this repo (kernel/daxfs/), not a patch: `daxfs:<ref>`
# builds with that directory taken from <ref> instead of the working tree
# (via ASDAX_DAXFS_SRC), so a baseline is any commit that predates the
# daxfs change under test.
set -euo pipefail
P="$(cd "$(dirname "$0")/.." && pwd)"
DROP="${1:?usage: scripts/kernel-ab.sh <patch, e.g. 0005 | daxfs:<git ref>> [--keep-baseline]}"
KEEP="${2:-}"
JOBS="${JOBS:-8}"
export JOBS
mkdir -p "$P/build/ab"

if [[ "$DROP" == daxfs:* ]]; then
    REF="${DROP#daxfs:}"
    SLUG="daxfs-$(git -C "$P" rev-parse --short "$REF^{commit}")"
    OUTDIR="$P/build/ab/$SLUG"
    BASELINE="daxfs from $REF"
    # Refuses a ref that predates kernel/daxfs/ (git archive: pathspec error).
    rm -rf "$OUTDIR/src"
    mkdir -p "$OUTDIR/src"
    git -C "$P" archive "$REF" kernel/daxfs | tar -x -C "$OUTDIR/src"
    # Scoped to the baseline build only: an exported variable would leak
    # into the canonical rebuild below and leave the baseline installed.
    BASELINE_BUILD=(env "ASDAX_DAXFS_SRC=$OUTDIR/src/kernel/daxfs" make -C "$P" kernel)
else
    MATCH="$(compgen -G "$P/patches/kernel/${DROP}*.patch" | head -1 || true)"
    if [ -z "$MATCH" ]; then
        echo "no patch matches '$DROP' in patches/kernel/" >&2
        exit 1
    fi
    SLUG="$(basename "$MATCH" .patch)"
    OUTDIR="$P/build/ab/$SLUG"
    BASELINE="patch $SLUG dropped"
    BASELINE_BUILD=(make -C "$P" kernel)

    mv -f "$MATCH" "$OUTDIR.patch.dropped"
    restore_trap() {
        mv -f "$OUTDIR.patch.dropped" "$P/patches/kernel/$SLUG.patch" 2>/dev/null || true
    }
    trap restore_trap EXIT
fi

"${BASELINE_BUILD[@]}"
mkdir -p "$OUTDIR"
cp -f "$P/build/kernel/Image" "$OUTDIR/Image"
echo "baseline saved: $OUTDIR/Image ($BASELINE)"

if [[ "$DROP" != daxfs:* ]]; then
    restore_trap
    trap - EXIT
fi

if [ "$KEEP" != "--keep-baseline" ]; then
    make -C "$P" kernel
    # Every rebuild relinks with a fresh timestamp, so an Image still equal
    # to the baseline means this build did nothing and the baseline is what
    # is installed.
    if cmp -s "$OUTDIR/Image" "$P/build/kernel/Image"; then
        echo "canonical kernel was not rebuilt; $P/build/kernel/Image is still the baseline" >&2
        exit 1
    fi
    echo "canonical kernel restored: $P/build/kernel/Image"
fi
